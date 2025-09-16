# scrape_data_only.py
"""
Fast scraper: only extracts text from the table and paginates.
Behavior:
 - headless for speed
 - appends scraped rows to scraped_data.csv after each page (incremental)
 - logs errors to error_log.txt
 - writes summary.txt with pages scraped / total rows after each page
 - tries to correctly detect the header row (background-color:#1C5E55) to produce proper column names
"""

import asyncio
import logging
import os
import time
from typing import List, Dict, Any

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
    It prefers the header <tr> which uses background-color:#1C5E55 (case-insensitive).
    Fallbacks:
      - <th> elements if present
      - first header-like <tr> with td children
    """
    try:
        await page.wait_for_selector("#dgPro", timeout=8000)
    except PlaywrightTimeoutError:
        return []

    # Try: header <tr> with style including "1C5E55"
    trs = await page.query_selector_all("#dgPro tr")
    for tr in trs:
        style = (await tr.get_attribute("style") or "").lower()
        # exact match used on site: background-color:#1C5E55
        if "background-color:#1c5e55" in style or "background-color:#1c5e55" in style:
            # gather td texts from this header row
            tds = await tr.query_selector_all("td, th")
            headers = []
            for td in tds:
                txt = (await td.inner_text()).strip()
                headers.append(txt or "")
            if headers:
                return headers

    # fallback: use <th> elements anywhere in table
    ths = await page.query_selector_all("#dgPro th")
    if ths:
        headers = []
        for th in ths:
            txt = (await th.inner_text()).strip()
            headers.append(txt or "")
        if headers:
            return headers

    # fallback: second tr (often header) - find the first tr that contains textual headings (like 'Inw.' or 'Industry Name')
    for tr in trs:
        tds = await tr.query_selector_all("td, th")
        if not tds:
            continue
        texts = [ (await td.inner_text()).strip().lower() for td in tds ]
        # heuristic: if any common header word present
        if any(k in " ".join(texts) for k in ("inw.", "industry", "consent", "uploaded")):
            headers = []
            for td in tds:
                txt = (await td.inner_text()).strip()
                headers.append(txt or "")
            return headers

    # final fallback: construct generic col names based on first data row
    first_data_tr = None
    for tr in trs:
        tds = await tr.query_selector_all("td")
        if tds:
            first_data_tr = tr
            break
    if first_data_tr:
        tds = await first_data_tr.query_selector_all("td")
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
        # skip header row with that distinctive color or bold text
        if "background-color:#1c5e55" in style or "background-color:#1c5e55" in style or "font-weight:bold" in style:
            continue
        # skip pager row that contains anchor page links or only one cell with numbers
        if await tr.query_selector("span") and len(await tr.query_selector_all("td")) <= 1:
            continue
        # include rows with td cells and at least one non-empty cell that look like data
        tds = await tr.query_selector_all("td")
        if tds:
            # skip rows that are purely pager when they have many a hrefs in a single td but no data
            # heuristic: treat row as data row when first td contains digits (Inw.)
            first_text = (await tds[0].inner_text()).strip() if tds else ""
            if first_text == "":
                # still include if not obviously header/pager
                data_rows.append(tr)
            else:
                data_rows.append(tr)
    return data_rows


async def row_to_dict(row_handle, headers: List[str]) -> Dict[str, str]:
    """Convert a row ElementHandle to a dict mapping headers->text (or col_N)."""
    tds = await row_handle.query_selector_all("td")
    values = []
    for td in tds:
        # normalize whitespace and remove NBSP
        txt = (await td.inner_text()).replace("\xa0", " ").strip()
        values.append(" ".join(txt.split()))
    row_dict: Dict[str, str] = {}
    if headers and len(headers) == len(values):
        for h, v in zip(headers, values):
            key = h if h else ""
            row_dict[key] = v
    else:
        # map by position using available headers if any, else generic names
        for i, v in enumerate(values, start=1):
            if headers and i - 1 < len(headers) and headers[i - 1]:
                key = headers[i - 1]
            else:
                key = f"col_{i}"
            row_dict[key] = v
    return row_dict


async def find_and_click_next(page, current_page_number: int) -> bool:
    """
    Try to click pager link for next page. Return True if navigation happened, False if no next page.
    """
    try:
        await page.wait_for_selector("#dgPro", timeout=5000)
    except PlaywrightTimeoutError:
        return False

    trs = await page.query_selector_all("#dgPro tr")
    pager_tr = None
    for tr in trs:
        # pager row typically has anchors for page numbers
        if await tr.query_selector("a") or await tr.query_selector("span"):
            # but ensure it's the top row of pager (has multiple anchors)
            anchors = await tr.query_selector_all("a")
            if anchors and len(anchors) > 0:
                pager_tr = tr
                break

    if not pager_tr:
        return False

    anchors = await pager_tr.query_selector_all("a")
    target_text = str(current_page_number + 1)
    for a in anchors:
        try:
            txt = (await a.inner_text()).strip()
            if txt == target_text:
                logger.info(f"Clicking next page '{txt}'")
                try:
                    async with page.expect_navigation(timeout=15000):
                        await a.click()
                except PlaywrightTimeoutError:
                    # try click without expecting nav
                    try:
                        await a.click()
                    except Exception:
                        pass
                # wait for table reload
                try:
                    await page.wait_for_selector("#dgPro", timeout=10000)
                except PlaywrightTimeoutError:
                    pass
                return True
        except Exception:
            continue

    # try '...' to expand
    for a in anchors:
        try:
            txt = (await a.inner_text()).strip()
            if txt == "...":
                logger.info("Clicking pager '...' to reveal more pages")
                try:
                    async with page.expect_navigation(timeout=10000):
                        await a.click()
                except PlaywrightTimeoutError:
                    try:
                        await a.click()
                    except Exception:
                        pass
                try:
                    await page.wait_for_selector("#dgPro", timeout=8000)
                except PlaywrightTimeoutError:
                    pass
                return True
        except Exception:
            continue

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
        browser = await pw.chromium.launch(headless=False)  # headless for speed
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
            page_rows_count = 0
            try:
                headers = await extract_table_headers(page)
                if not headers:
                    logger.debug("No explicit headers found; will use generic col names.")
                data_rows = await get_data_rows_handles(page)

                if not data_rows:
                    logger.info(f"No data rows found on page {page_number}.")
                page_page_results: List[Dict[str, Any]] = []
                for row_handle in data_rows:
                    try:
                        row_dict = await row_to_dict(row_handle, headers)
                        # add page info for traceability
                        row_dict["__page"] = page_number
                        page_page_results.append(row_dict)
                    except Exception as e_row:
                        logger.error(f"Error extracting row on page {page_number}: {e_row}", exc_info=True)

                # Append page results to CSV immediately (incremental)
                if page_page_results:
                    df_page = pd.DataFrame(page_page_results)
                    # Ensure consistent column order: use headers (if available) + extras + __page
                    if headers:
                        # normalize headers: drop empty header names and replace with col_N
                        normalized = []
                        for i, h in enumerate(headers, start=1):
                            name = h.strip() if h and h.strip() else f"col_{i}"
                            normalized.append(name)
                        # add any columns found in df_page that are not in normalized
                        extra_cols = [c for c in df_page.columns if c not in normalized and c != "__page"]
                        cols_order = normalized + extra_cols + ["__page"]
                        # reindex to that order (add missing columns with empty values)
                        for c in cols_order:
                            if c not in df_page.columns:
                                df_page[c] = ""
                        df_page = df_page[cols_order]
                    else:
                        # ensure __page last
                        cols = [c for c in df_page.columns if c != "__page"] + ["__page"]
                        df_page = df_page[cols]

                    # write/append to CSV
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
                    # even if page had zero rows, still write summary
                    logger.info(f"Page {page_number} had no rows; skipping CSV write.")

                # update summary file
                try:
                    save_summary(pages_scraped_with_rows, total_rows)
                except Exception as e_sum:
                    logger.error(f"Failed to update summary after page {page_number}: {e_sum}", exc_info=True)

                duration = time.time() - page_start
                logger.info(f"Parsed page {page_number}: rows={len(page_page_results)}, duration={duration:.1f}s")

            except Exception as e:
                # fatal error on this page — log to error file and continue
                logger.error(f"Exception while parsing page {page_number}: {e}", exc_info=True)

            # attempt to go to next page
            try:
                navigated = await find_and_click_next(page, page_number)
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
