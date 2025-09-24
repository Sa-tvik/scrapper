# scrape_data_only.py
"""
Fast scraper: only extracts text from the table and paginates.
Features:
 - headless for speed
 - appends scraped rows to scraped_data.csv after each page (incremental)
 - logs errors to error_log.txt and main scrape.log
 - writes summary.txt with pages scraped / total rows after each page
 - robust pagination that handles the two '...' entries (back and forward)
"""

import asyncio
import logging
import os
import time
from typing import List, Dict, Any, Optional

import pandas as pd
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

BASE_URL = "https://xgn.karnataka.gov.in/CSHARP/ALLConsentOrder.aspx"
OUTPUT_CSV = "scraped_data.csv"
SUMMARY_TXT = "summary.txt"
ERROR_LOG = "error_log.txt"
MAIN_LOG = "scrape.log"
os.makedirs(".", exist_ok=True)

# ---------- Logging ----------
logger = logging.getLogger("scrape-data-only")
logger.setLevel(logging.INFO)

# console handler
ch = logging.StreamHandler()
ch.setLevel(logging.INFO)
ch.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logger.addHandler(ch)

# file handler for all logs
fh = logging.FileHandler(MAIN_LOG, mode="a", encoding="utf-8")
fh.setLevel(logging.INFO)
fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logger.addHandler(fh)

# separate file handler for errors (stack traces)
eh = logging.FileHandler(ERROR_LOG, mode="a", encoding="utf-8")
eh.setLevel(logging.ERROR)
eh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s\n"))
logger.addHandler(eh)


async def extract_table_headers(page) -> List[str]:
    """
    Detect and return header texts for the #dgPro table.
    Preference:
      1) <tr> with style background-color:#1C5E55
      2) <th> elements
      3) heuristic row containing 'Inw.' or 'Industry'
      4) fallback to generic col_N based on first data row
    """
    try:
        await page.wait_for_selector("#dgPro", timeout=8000)
    except PlaywrightTimeoutError:
        return []

    trs = await page.query_selector_all("#dgPro tr")
    for tr in trs:
        style = (await tr.get_attribute("style") or "").lower()
        if "background-color:#1c5e55" in style or "background-color:#1C5E55".lower() in style:
            tds = await tr.query_selector_all("td, th")
            headers = []
            for td in tds:
                txt = (await td.inner_text()).strip()
                headers.append(txt or "")
            if headers:
                return headers

    # fallback: any <th>
    ths = await page.query_selector_all("#dgPro th")
    if ths:
        headers = []
        for th in ths:
            txt = (await th.inner_text()).strip()
            headers.append(txt or "")
        if headers:
            return headers

    # fallback: find a row with common header words
    for tr in trs:
        tds = await tr.query_selector_all("td, th")
        if not tds:
            continue
        texts = [ (await td.inner_text()).strip().lower() for td in tds ]
        joined = " ".join(texts)
        if any(k in joined for k in ("inw.", "industry", "consent", "uploaded", "inward")):
            headers = [ (await td.inner_text()).strip() or "" for td in tds ]
            return headers

    # final fallback: generic column names from first data row
    for tr in trs:
        tds = await tr.query_selector_all("td")
        if tds:
            headers = [f"col_{i+1}" for i in range(len(tds))]
            return headers

    return []


async def get_data_rows_handles(page):
    """Return ElementHandle list for data rows inside #dgPro (skipping pager/header rows)."""
    try:
        await page.wait_for_selector("#dgPro", timeout=8000)
    except PlaywrightTimeoutError:
        return []

    all_trs = await page.query_selector_all("#dgPro tr")
    data_rows = []
    for tr in all_trs:
        style = (await tr.get_attribute("style") or "").lower()
        # skip header row with that distinctive color or bold row
        if "background-color:#1c5e55" in style or "font-weight:bold" in style:
            continue

        # skip pager row (contains many anchors/spans in a single td)
        anchors = await tr.query_selector_all("a, span")
        tds = await tr.query_selector_all("td")
        # if the row has many anchors and few td cells, it's probably pager
        if anchors and len(tds) <= 1:
            # pager
            continue

        # consider as data row if it has td cells
        if tds:
            data_rows.append(tr)
    return data_rows


async def row_to_dict(row_handle, headers: List[str]) -> Dict[str, str]:
    """Convert a row ElementHandle to a dict mapping headers->text (or col_N)."""
    tds = await row_handle.query_selector_all("td")
    values = []
    for td in tds:
        txt = (await td.inner_text()).replace("\xa0", " ").strip()
        values.append(" ".join(txt.split()))
    row_dict: Dict[str, str] = {}
    if headers and len(headers) == len(values):
        for h, v in zip(headers, values):
            key = h.strip() if h and h.strip() else ""
            row_dict[key] = v
    else:
        for i, v in enumerate(values, start=1):
            if headers and i - 1 < len(headers) and headers[i - 1].strip():
                key = headers[i - 1].strip()
            else:
                key = f"col_{i}"
            row_dict[key] = v
    return row_dict


async def find_pager_row(page) -> Optional:
    """
    Return the pager <tr> ElementHandle (first tr in #dgPro which contains multiple anchors/spans).
    """
    try:
        await page.wait_for_selector("#dgPro", timeout=8000)
    except PlaywrightTimeoutError:
        return None

    trs = await page.query_selector_all("#dgPro tr")
    for tr in trs:
        anchors = await tr.query_selector_all("a, span")
        # pager row usually contains multiple anchors/spans in a single td (the top row)
        if anchors and len(anchors) > 1:
            return tr
    return None


async def parse_pager_items(pager_tr):
    """
    Return a list of (node, text) for anchors and spans in pager_tr in DOM order.
    """
    nodes = []
    # select anchors and spans
    items = await pager_tr.query_selector_all("a, span")
    for it in items:
        txt = (await it.inner_text()).strip()
        nodes.append((it, txt))
    return nodes


async def go_to_next_page(page, current_page_number: int) -> bool:
    """
    Navigate to the next page in the pager.
    Handles two '...' items (back and forward).
    Returns True if navigation happened, False if no next page.
    """
    try:
        pager_tr = await find_pager_row(page)
        if not pager_tr:
            logger.info("Pager row not found.")
            return False

        items = await parse_pager_items(pager_tr)
        if not items:
            return False

        # Find current page index from span (preferred) or from current_page_number
        current_index = None
        for idx, (node, txt) in enumerate(items):
            # we treat spans and anchors the same here; span usually indicates current
            try:
                if txt.isdigit() and int(txt) == current_page_number:
                    current_index = idx
                    break
            except Exception:
                continue

        # target next page text
        target_text = str(current_page_number + 1)

        # Try to find direct link for next page
        for idx, (node, txt) in enumerate(items):
            if txt == target_text:
                logger.info(f"Found direct next page link '{target_text}' in pager — clicking.")
                try:
                    async with page.expect_navigation(timeout=15000):
                        await node.click()
                except PlaywrightTimeoutError:
                    # some ASP.NET postbacks don't trigger navigation event detection; click anyway
                    try:
                        await node.click()
                    except Exception:
                        pass
                # wait for table reload
                try:
                    await page.wait_for_selector("#dgPro", timeout=10000)
                except PlaywrightTimeoutError:
                    pass
                return True

        # If direct next page not present, we likely need to click the '...' anchor that is after the current page
        ellipsis_indices = [i for i, (_n, t) in enumerate(items) if t == "..."]
        if not ellipsis_indices:
            # no '...' to expand, so there's truly no next page visible
            logger.info("No direct next page and no '...' found. End of pagination.")
            return False

        # compute index of a suitable '...' to click:
        # prefer the '...' whose index is greater than the current_index (i.e., the forward ellipsis).
        chosen_idx = None
        if current_index is not None:
            # pick ellipsis with index > current_index, if any
            forward = [ei for ei in ellipsis_indices if ei > current_index]
            if forward:
                chosen_idx = forward[0]
            else:
                # all ellipses are before current_index: pick the last ellipsis (best effort)
                chosen_idx = ellipsis_indices[-1]
        else:
            # If we don't know current_index, choose the last ellipsis (typically forward)
            chosen_idx = ellipsis_indices[-1]

        node_to_click, node_text = items[chosen_idx]
        logger.info(f"Clicking pager ellipsis ('...') at index {chosen_idx} to reveal more pages.")
        try:
            async with page.expect_navigation(timeout=15000):
                await node_to_click.click()
        except PlaywrightTimeoutError:
            try:
                await node_to_click.click()
            except Exception:
                pass

        # wait for table reload
        try:
            await page.wait_for_selector("#dgPro", timeout=10000)
        except PlaywrightTimeoutError:
            pass

        # after expanding, attempt to find direct next page again (one more attempt)
        # do not recursively loop too deep; do a single re-check
        pager_tr2 = await find_pager_row(page)
        if not pager_tr2:
            return False
        items2 = await parse_pager_items(pager_tr2)
        for (node, txt) in items2:
            if txt == target_text:
                logger.info(f"After expanding, found target page {target_text}; clicking.")
                try:
                    async with page.expect_navigation(timeout=15000):
                        await node.click()
                except PlaywrightTimeoutError:
                    try:
                        await node.click()
                    except Exception:
                        pass
                try:
                    await page.wait_for_selector("#dgPro", timeout=10000)
                except PlaywrightTimeoutError:
                    pass
                return True

        # if still not found, return False (no more pages reachable)
        logger.info("After expanding '...', next page link still not found.")
        return False

    except Exception as e:
        logger.error(f"Error in go_to_next_page: {e}", exc_info=True)
        return False


def save_summary(pages_scraped: int, total_rows: int):
    """Write a brief summary to summary.txt (overwrites each run)."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    content = (
        f"Last updated: {ts}\n"
        f"Pages scraped (with rows): {pages_scraped}\n"
        f"Total rows scraped: {total_rows}\n"
    )
    try:
        with open(SUMMARY_TXT, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        logger.error(f"Failed to write summary.txt: {e}")


async def run_scrape():
    page_number = 1
    pages_scraped_with_rows = 0
    total_rows = 0

    # track whether we've already written CSV header
    csv_header_written = os.path.exists(OUTPUT_CSV) and os.path.getsize(OUTPUT_CSV) > 0

    async with async_playwright() as pw:
        # headless True for speed
        browser = await pw.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()
        logger.info(f"Opening {BASE_URL}")
        await page.goto(BASE_URL)
        try:
            await page.wait_for_selector("#dgPro", timeout=15000)
        except PlaywrightTimeoutError:
            logger.warning("Initial dgPro not found; continuing anyway")

        # Main pagination loop
        while True:
            logger.info(f"=== Processing page {page_number} ===")
            page_start = time.time()
            try:
                headers = await extract_table_headers(page)
                if not headers:
                    logger.debug("No explicit headers found; will use generic col names.")
                data_rows = await get_data_rows_handles(page)

                page_page_results: List[Dict[str, Any]] = []
                for row_handle in data_rows:
                    try:
                        row_dict = await row_to_dict(row_handle, headers)
                        row_dict["__page"] = page_number
                        page_page_results.append(row_dict)
                    except Exception as e_row:
                        logger.error(f"Error extracting row on page {page_number}: {e_row}", exc_info=True)

                # Append page results to CSV immediately (incremental)
                if page_page_results:
                    df_page = pd.DataFrame(page_page_results)

                    # Build normalized header order
                    if headers:
                        normalized = []
                        for i, h in enumerate(headers, start=1):
                            name = h.strip() if h and h.strip() else f"col_{i}"
                            normalized.append(name)
                        extra_cols = [c for c in df_page.columns if c not in normalized and c != "__page"]
                        cols_order = normalized + extra_cols + ["__page"]
                        for c in cols_order:
                            if c not in df_page.columns:
                                df_page[c] = ""
                        df_page = df_page[cols_order]
                    else:
                        cols = [c for c in df_page.columns if c != "__page"] + ["__page"]
                        df_page = df_page[cols]

                    try:
                        write_header = not csv_header_written
                        df_page.to_csv(OUTPUT_CSV, mode="a", index=False, header=write_header, encoding="utf-8")
                        if write_header:
                            csv_header_written = True
                        rows_written = len(df_page)
                        total_rows += rows_written
                        pages_scraped_with_rows += 1
                        logger.info(f"Wrote {rows_written} rows from page {page_number} to {OUTPUT_CSV} (total_rows={total_rows}).")
                    except Exception as e_save:
                        logger.error(f"Failed to append CSV for page {page_number}: {e_save}", exc_info=True)
                else:
                    logger.info(f"Page {page_number} had no rows; skipping CSV write.")

                # update summary file
                try:
                    save_summary(pages_scraped_with_rows, total_rows)
                except Exception as e_sum:
                    logger.error(f"Failed to update summary after page {page_number}: {e_sum}", exc_info=True)

                duration = time.time() - page_start
                logger.info(f"Parsed page {page_number}: rows={len(page_page_results)}, duration={duration:.1f}s")

            except Exception as e:
                logger.error(f"Exception while parsing page {page_number}: {e}", exc_info=True)

            # attempt to go to next page
            try:
                navigated = await go_to_next_page(page, page_number)
                if not navigated:
                    logger.info("No further pages found - finishing.")
                    break
                # increment page number on successful navigation
                page_number += 1
            except Exception as e_nav:
                logger.error(f"Error while attempting pagination from page {page_number}: {e_nav}", exc_info=True)
                break

        # final summary save
        try:
            save_summary(pages_scraped_with_rows, total_rows)
            logger.info(f"Scrape finished. Pages with rows: {pages_scraped_with_rows}, total rows: {total_rows}")
        except Exception as e_final:
            logger.error(f"Error during final summary save: {e_final}", exc_info=True)

        await context.close()
        await browser.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_scrape())
    except KeyboardInterrupt:
        logger.info("Interrupted by user; exiting.")
    except Exception as e:
        logger.error(f"Unhandled exception in scraper: {e}", exc_info=True)
