# main.py
import asyncio
import logging
import os
import time
from typing import List, Optional, Dict, Any

import pandas as pd
from playwright.async_api import (
    async_playwright,
    TimeoutError as PlaywrightTimeoutError,
    Page,
    BrowserContext,
)

# ---------- Configuration ----------
BASE_URL = "https://xgn.karnataka.gov.in/CSHARP/ALLConsentOrder.aspx"
DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

ERROR_LOG = "error_log.txt"
SUMMARY_FILE = "summary.txt"
EXCEL_FILE = "scraped_data.xlsx"

# ---------- Logging ----------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("karnataka-scraper")


# ---------- Helpers ----------
def now_ts_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def sanitize_filename(name: str) -> str:
    invalid = '<>:"/\\|?*\n\r\t'
    out = "".join((c if c not in invalid else "_") for c in name)
    out = " ".join(out.split())
    return out[:200]


def append_error_log(message: str, inward: Optional[str] = None, page_number: Optional[int] = None):
    entry = f"{now_ts_str()} - ERROR -"
    if page_number is not None:
        entry += f" [Page {page_number}]"
    if inward:
        entry += f" [Inward {inward}]"
    entry += " " + message + "\n"
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(entry)


def append_summary(line: str):
    with open(SUMMARY_FILE, "a", encoding="utf-8") as f:
        f.write(f"{now_ts_str()} - {line}\n")


async def save_bytes_to_file(content: bytes, filename: str) -> str:
    path = os.path.join(DOWNLOAD_DIR, sanitize_filename(filename))
    with open(path, "wb") as f:
        f.write(content)
    return path


# ---------- Table parsing helper ----------
async def get_data_rows(page: Page) -> List:
    try:
        await page.wait_for_selector("#dgPro", timeout=8000)
    except PlaywrightTimeoutError:
        return []
    all_rows = await page.query_selector_all("#dgPro tr")
    data_rows = []
    for row in all_rows:
        align = (await row.get_attribute("align")) or ""
        style = (await row.get_attribute("style")) or ""
        if await row.query_selector("span"):
            # pager row
            continue
        header_cells = await row.query_selector_all("th, td")
        header_text = ""
        if header_cells:
            try:
                header_text = (await header_cells[0].inner_text()).strip().lower()
            except Exception:
                header_text = ""
        if "background-color:#1C5E55".lower() in style.lower() or "industry name" in header_text:
            continue
        if "center" in align.lower():
            data_rows.append(row)
    return data_rows


# ---------- Scraper ----------
class KarnatakaScraper:
    def __init__(self):
        self.base_url = BASE_URL
        self.download_dir = DOWNLOAD_DIR
        self.page_number = 1
        self.records: List[Dict[str, Any]] = []

    async def _requery_click_with_retry(self, page: Page, sel_or_handle, retries=2, timeout=8000) -> bool:
        """
        sel_or_handle may be a string selector (id) or an ElementHandle.
        Use locator.click where possible and retry once if detached.
        """
        last_exc = None
        for attempt in range(retries):
            try:
                if isinstance(sel_or_handle, str):
                    # selector
                    locator = page.locator(sel_or_handle).first
                    await locator.click(timeout=timeout)
                else:
                    # element handle fallback
                    await sel_or_handle.click(timeout=timeout)
                return True
            except Exception as e:
                last_exc = e
                await asyncio.sleep(0.15)
                continue
        logger.debug(f"requery_click_with_retry failed after {retries} attempts: {last_exc}")
        return False

    async def download_consent(self, page: Page, consent_anchor, row_index: int, inward_text: str) -> Optional[str]:
        try:
            logger.info(f"[Row {row_index}] Clicking Consent link...")
            aid = await consent_anchor.get_attribute("id")
            if aid:
                sel = f"#{aid}"
                async with page.expect_download(timeout=30000) as dl_info:
                    await page.locator(sel).first.click()
            else:
                async with page.expect_download(timeout=30000) as dl_info:
                    await consent_anchor.click()
            download = await dl_info.value
            filename = f"{int(time.time()*1000)}_consent.pdf"
            filepath = os.path.join(self.download_dir, sanitize_filename(filename))
            await download.save_as(filepath)
            logger.info(f"[Row {row_index}] Saved Consent as: {filepath}")
            return filepath
        except PlaywrightTimeoutError:
            msg = f"Consent click did not trigger a Playwright download (timeout)."
            logger.warning(f"[Row {row_index}] {msg}")
            append_error_log(msg, inward_text, page_number=self.page_number)
            return None
        except Exception as e:
            msg = f"Error downloading Consent: {e}"
            logger.error(f"[Row {row_index}] {msg}")
            append_error_log(msg, inward_text, page_number=self.page_number)
            return None

    async def download_uploaded(self, page: Page, context: BrowserContext, uploaded_anchor, row_index: int, inward_text: str) -> List[str]:
        saved_files: List[str] = []
        try:
            logger.info(f"[Row {row_index}] Clicking Uploaded Doc link to open intermediate page...")
            aid = await uploaded_anchor.get_attribute("id")
            if aid:
                sel = f"#{aid}"
                try:
                    async with page.expect_navigation(timeout=20000):
                        await page.locator(sel).first.click()
                except PlaywrightTimeoutError:
                    logger.debug(f"[Row {row_index}] uploaded anchor navigation timed out; continuing.")
            else:
                try:
                    async with page.expect_navigation(timeout=20000):
                        await uploaded_anchor.click()
                except PlaywrightTimeoutError:
                    logger.debug(f"[Row {row_index}] uploaded anchor navigation timed out; continuing.")

            # wait for GridView1 (intermediate listing)
            try:
                await page.wait_for_selector("table#GridView1", timeout=15000)
            except PlaywrightTimeoutError:
                msg = "Intermediate GridView1 not found after clicking uploaded link."
                logger.warning(f"[Row {row_index}] {msg}")
                append_error_log(msg, inward_text, page_number=self.page_number)
                await self._safe_go_back(page, context, times=1)
                return saved_files

            final_anchors = await page.query_selector_all("#GridView1 a")
            if not final_anchors:
                final_anchors = await page.query_selector_all("table#GridView1 a")
            if not final_anchors:
                msg = "No final document links found in GridView1."
                logger.warning(f"[Row {row_index}] {msg}")
                append_error_log(msg, inward_text, page_number=self.page_number)
                await self._safe_go_back(page, context, times=1)
                return saved_files

            logger.info(f"[Row {row_index}] Found {len(final_anchors)} uploaded document link(s) to process.")

            for idx, fa in enumerate(final_anchors, start=1):
                try:
                    fa_id = await fa.get_attribute("id")
                    if fa_id:
                        final_sel = f"#{fa_id}"
                        final_locator = page.locator(final_sel).first
                    else:
                        # fallback to fa handle (ElementHandle)
                        final_locator = fa

                    logger.info(f"[Row {row_index}] Clicking final uploaded doc link #{idx}...")

                    # Try to capture a popup
                    popup_page = None
                    try:
                        async with page.expect_popup(timeout=20000) as pop_info:
                            # use locator click, retries built-in by try/except above
                            if isinstance(final_locator, str):
                                await page.locator(final_locator).first.click()
                            else:
                                # try locator.click if it's actually a locator object
                                if hasattr(final_locator, "click"):
                                    await final_locator.click()
                                else:
                                    await fa.click()
                        popup_page = await pop_info.value
                    except PlaywrightTimeoutError:
                        # popup didn't open — try navigation in same tab
                        try:
                            async with page.expect_navigation(timeout=15000):
                                # use locator click where possible
                                if isinstance(final_locator, str):
                                    await page.locator(final_locator).first.click()
                                else:
                                    if hasattr(final_locator, "click"):
                                        await final_locator.click()
                                    else:
                                        await fa.click()
                            popup_page = page
                        except PlaywrightTimeoutError:
                            msg = f"Clicking final link did not open popup or navigate (timeout)."
                            logger.warning(f"[Row {row_index}] {msg}")
                            append_error_log(msg, inward_text, page_number=self.page_number)
                            continue

                    # attempt to detect pdf response by header OR by magic bytes
                    pdf_response = None
                    try:
                        def pdf_pred(r):
                            ct = (r.headers.get("content-type") or "")
                            # do not rely only on header
                            if "pdf" in ct.lower():
                                return True
                            # in some cases server doesn't set content-type; check later by bytes
                            return False

                        # wait for response that probably has PDF ct
                        try:
                            if popup_page and popup_page is not page:
                                await popup_page.wait_for_load_state("networkidle", timeout=8000)
                                pdf_response = await popup_page.wait_for_response(pdf_pred, timeout=8000)
                            else:
                                pdf_response = await page.wait_for_response(pdf_pred, timeout=8000)
                        except PlaywrightTimeoutError:
                            pdf_response = None
                    except Exception:
                        pdf_response = None

                    saved = False
                    # if we got a pdf_response with header indicating PDF -> save
                    if pdf_response:
                        try:
                            body = await pdf_response.body()
                            # check PDF magic just in case content-type lied
                            if body[:4] == b"%PDF" or "pdf" in (pdf_response.headers.get("content-type") or "").lower():
                                fname = f"{int(time.time()*1000)}_uploaded_{row_index}_{idx}.pdf"
                                saved = True
                                saved_path = await save_bytes_to_file(body, fname)
                                saved_files.append(saved_path)
                                logger.info(f"[Row {row_index}] Saved Uploaded PDF #{idx} as: {saved_path}")
                        except Exception as e:
                            msg = f"Failed saving PDF #{idx}: {e}"
                            logger.error(f"[Row {row_index}] {msg}")
                            append_error_log(msg, inward_text, page_number=self.page_number)

                    if not saved:
                        # fallback to direct GET of popup URL (or page URL)
                        try:
                            target_url = (popup_page.url if (popup_page and popup_page is not page) else page.url) or ""
                            if not target_url:
                                msg = "No URL available for fallback fetch."
                                logger.warning(f"[Row {row_index}] {msg}")
                                append_error_log(msg, inward_text, page_number=self.page_number)
                            else:
                                logger.info(f"[Row {row_index}] Attempting fallback direct request to URL: {target_url}")
                                cookies = await context.cookies()
                                cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                                headers = {
                                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
                                    "Accept": "application/pdf, */*; q=0.8",
                                    "Referer": page.url or self.base_url,
                                    "Cookie": cookie_header
                                }
                                resp = await context.request.get(target_url, headers=headers, timeout=60000)
                                # Try to get bytes even if content-type missing
                                if resp.ok:
                                    body = await resp.body()
                                    # check PDF magic bytes
                                    if body and body[:4] == b"%PDF":
                                        fname = f"{int(time.time()*1000)}_uploaded_{row_index}_{idx}.pdf"
                                        saved_path = await save_bytes_to_file(body, fname)
                                        saved_files.append(saved_path)
                                        logger.info(f"[Row {row_index}] (fallback) Saved Uploaded PDF #{idx} as: {saved_path}")
                                        saved = True
                                    else:
                                        # not PDF by magic bytes; still log helpful info
                                        ct = resp.headers.get("content-type")
                                        msg = f"Fallback HTTP fetch failed or not PDF (status {resp.status}, ct={ct})"
                                        logger.warning(f"[Row {row_index}] {msg}")
                                        append_error_log(msg, inward_text, page_number=self.page_number)
                                else:
                                    msg = f"Fallback HTTP fetch returned non-ok status {resp.status}"
                                    logger.warning(f"[Row {row_index}] {msg}")
                                    append_error_log(msg, inward_text, page_number=self.page_number)
                        except Exception as e:
                            msg = f"Fallback HTTP fetch error: {e}"
                            logger.error(f"[Row {row_index}] {msg}")
                            append_error_log(msg, inward_text, page_number=self.page_number)

                    # close popup if separate
                    try:
                        if popup_page and popup_page is not page:
                            await popup_page.close()
                    except Exception:
                        pass

                    # little delay to let page settle
                    await asyncio.sleep(0.15)

                except Exception as e:
                    msg = f"Error processing final uploaded anchor #{idx}: {e}"
                    logger.error(f"[Row {row_index}] {msg}")
                    append_error_log(msg, inward_text, page_number=self.page_number)
                    continue

            # after processing, go back once
            await self._safe_go_back(page, context, times=1)
            return saved_files

        except Exception as e:
            msg = f"Error in download_uploaded: {e}"
            logger.error(f"[Row {row_index}] {msg}")
            append_error_log(msg, inward_text, page_number=self.page_number)
            try:
                await self._safe_go_back(page, context, times=1)
            except Exception:
                pass
            return saved_files

    async def _safe_go_back(self, page: Page, context: BrowserContext, times=1) -> bool:
        for _ in range(times):
            try:
                await page.go_back(timeout=20000)
                await page.wait_for_selector("#dgPro", timeout=15000)
                return True
            except Exception as e:
                logger.error(f"Error while going back: {e}")
        # fallback reload and re-paginate
        try:
            logger.info("Fallback: reloading base page to restore state.")
            await page.goto(self.base_url, timeout=30000)
            # re-navigate to current page_number
            for _ in range(1, self.page_number):
                moved = await self.find_and_click_next(page)
                if not moved:
                    break
            try:
                await page.wait_for_selector("#dgPro", timeout=15000)
            except PlaywrightTimeoutError:
                logger.debug("dgPro not present after fallback reload.")
            return True
        except Exception as e:
            logger.error(f"Fallback reload failed: {e}")
            return False

    async def process_page(self, page: Page, context: BrowserContext) -> int:
        rows_processed = 0
        row_index = 0

        while True:
            rows = await get_data_rows(page)
            if row_index >= len(rows):
                break

            try:
                rows = await get_data_rows(page)
                if row_index >= len(rows):
                    break
                row = rows[row_index]
                cells = await row.query_selector_all("td")
                all_links = await row.query_selector_all("a[href*='__doPostBack']")
                consent_link = None
                uploaded_link = None
                for a in all_links:
                    href = (await a.get_attribute("href")) or ""
                    if "ctl00" in href:
                        consent_link = a
                    elif "ctl01" in href:
                        uploaded_link = a
                if not consent_link and all_links:
                    consent_link = all_links[0]
                if not uploaded_link:
                    if len(all_links) >= 2:
                        uploaded_link = all_links[1]
                    else:
                        all_a = await row.query_selector_all("a")
                        if len(all_a) >= 2:
                            uploaded_link = all_a[1]

                inward_text = ""
                try:
                    first_td = cells[0] if len(cells) > 0 else None
                    if first_td:
                        inward_text = (await first_td.inner_text()).strip()
                except Exception:
                    inward_text = ""

                logger.info(f"[Row {row_index+1}] Processing row Inward='{inward_text[:80]}' (page {self.page_number})")

                consent_path = None
                uploaded_paths: List[str] = []

                if consent_link:
                    aid = await consent_link.get_attribute("id")
                    if aid:
                        q = await page.query_selector(f"#{aid}")
                        if q:
                            consent_path = await self.download_consent(page, q, row_index+1, inward_text)
                        else:
                            consent_path = await self.download_consent(page, consent_link, row_index+1, inward_text)
                    else:
                        consent_path = await self.download_consent(page, consent_link, row_index+1, inward_text)
                else:
                    logger.debug(f"[Row {row_index+1}] No consent link found")

                if uploaded_link:
                    fresh_rows = await get_data_rows(page)
                    if row_index < len(fresh_rows):
                        fresh_row = fresh_rows[row_index]
                        candidates = await fresh_row.query_selector_all("a[href*='__doPostBack']")
                        uploaded_anchor = None
                        for a in candidates:
                            href = (await a.get_attribute("href")) or ""
                            if "ctl01" in href:
                                uploaded_anchor = a
                                break
                        if not uploaded_anchor and candidates:
                            uploaded_anchor = candidates[-1]
                        if uploaded_anchor:
                            uploaded_paths = await self.download_uploaded(page, context, uploaded_anchor, row_index+1, inward_text)
                        else:
                            logger.debug(f"[Row {row_index+1}] Uploaded anchor not found in fresh row.")
                    else:
                        logger.debug(f"[Row {row_index+1}] Row disappeared before processing uploaded link.")
                else:
                    logger.debug(f"[Row {row_index+1}] No uploaded link found")

                rec = {
                    "page": self.page_number,
                    "row_index": row_index+1,
                    "inward": inward_text,
                    "consent_path": consent_path or "",
                    "uploaded_paths": ";".join(uploaded_paths) if uploaded_paths else ""
                }
                self.records.append(rec)

                rows_processed += 1
                row_index += 1

            except Exception as e:
                inward_text_local = locals().get("inward_text", None)
                msg = f"Unexpected error processing row {row_index+1}: {e}"
                logger.error(msg)
                append_error_log(msg, inward_text_local, page_number=self.page_number)
                row_index += 1
                continue

        logger.info(f"Processed {rows_processed} interactive rows on page {self.page_number}.")
        return rows_processed

    async def find_and_click_next(self, page: Page) -> bool:
        try:
            trs = await page.query_selector_all("#dgPro tr")
            pager_tr = None
            for tr in trs:
                if await tr.query_selector("span") or await tr.query_selector("a"):
                    pager_tr = tr
                    break
            if not pager_tr:
                logger.info("Pager row not found.")
                return False

            anchors = await pager_tr.query_selector_all("a")
            target_text = str(self.page_number + 1)
            for a in anchors:
                txt = (await a.inner_text()).strip()
                if txt == target_text:
                    logger.info(f"Found next page link text='{txt}'; clicking to go to page {self.page_number+1}")
                    try:
                        async with page.expect_navigation(timeout=12000):
                            await a.click()
                    except PlaywrightTimeoutError:
                        try:
                            await a.click()
                        except Exception:
                            pass
                    try:
                        await page.wait_for_selector("#dgPro", timeout=10000)
                    except PlaywrightTimeoutError:
                        logger.debug("dgPro not visible after pager click.")
                    self.page_number += 1
                    return True

            for a in anchors:
                txt = (await a.inner_text()).strip()
                if txt == "...":
                    logger.info("Found '...' pager link; clicking it to reveal more pages.")
                    try:
                        async with page.expect_navigation(timeout=8000):
                            await a.click()
                    except PlaywrightTimeoutError:
                        try:
                            await a.click()
                        except Exception:
                            pass
                    try:
                        await page.wait_for_selector("#dgPro", timeout=8000)
                    except PlaywrightTimeoutError:
                        logger.debug("dgPro not visible after '...' click.")
                    return True

            logger.info("No page link for next page found in pager anchors.")
            return False

        except Exception as e:
            logger.error(f"Error finding/clicking next page: {e}")
            append_error_log(f"Error finding/clicking next page: {e}", inward=None, page_number=self.page_number)
            return False

    def save_excel(self):
        try:
            if not self.records:
                logger.info("No scraped records to save.")
                return
            df = pd.DataFrame(self.records)
            df.to_excel(EXCEL_FILE, index=False)
            logger.info(f"Saved {EXCEL_FILE}")
        except Exception as e:
            msg = f"Failed to save Excel: {e}"
            logger.error(msg)
            append_error_log(msg, inward=None, page_number=self.page_number)

    async def run(self):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=False)  # change to True when stable for speed
            context = await browser.new_context(accept_downloads=True)
            page = await context.new_page()

            logger.info(f"Opening {self.base_url}")
            await page.goto(self.base_url)
            try:
                await page.wait_for_selector("#dgPro", timeout=15000)
            except PlaywrightTimeoutError:
                logger.debug("Initial page load did not show dgPro but continuing.")

            while True:
                logger.info(f"=== Processing page {self.page_number} ===")
                parsed = await self.process_page(page, context)

                # save after page parsed
                try:
                    self.save_excel()
                    append_summary(f"Page {self.page_number} parsed: {parsed} records")
                except Exception as e:
                    msg = f"Error saving after page {self.page_number}: {e}"
                    logger.error(msg)
                    append_error_log(msg, inward=None, page_number=self.page_number)

                moved = await self.find_and_click_next(page)
                if not moved:
                    logger.info("No further pages found - finishing.")
                    break

            logger.info("Scraping finished. Closing browser.")
            await context.close()
            await browser.close()


# ---------- Entry ----------
def main():
    scraper = KarnatakaScraper()
    asyncio.run(scraper.run())


if __name__ == "__main__":
    main()
