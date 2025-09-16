# download_on_demand.py
import asyncio
import logging
import os
import time
from typing import List, Optional, Dict, Any

from playwright.async_api import (
    async_playwright,
    TimeoutError as PlaywrightTimeoutError,
    Page,
    BrowserContext,
)

# ---------- Configuration ----------
BASE_URL = "https://xgn.karnataka.gov.in/CSHARP/ALLConsentOrder.aspx"
DOWNLOAD_DIR = "scraped_documents"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

ERROR_LOG = "download_errors.txt"

# ---------- Logging ----------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("karnataka-downloader")


# ---------- Helpers ----------
def now_ts_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def sanitize_filename(name: str) -> str:
    invalid = '<>:"/\\|?*\n\r\t'
    out = "".join((c if c not in invalid else "_") for c in name)
    out = " ".join(out.split())
    return out[:200]


def append_error_log(message: str, inward: Optional[str] = None):
    entry = f"{now_ts_str()} - ERROR -"
    if inward:
        entry += f" [Inward {inward}]"
    entry += " " + message + "\n"
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(entry)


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


# ---------- Downloader ----------
class KarnatakaOnDemandDownloader:
    def __init__(self):
        self.base_url = BASE_URL
        self.download_dir = DOWNLOAD_DIR

    async def download_consent(self, page: Page, consent_anchor, inward_text: str) -> Optional[str]:
        try:
            logger.info(f"Clicking Consent link for Inward: {inward_text}")
            aid = await consent_anchor.get_attribute("id")
            if aid:
                sel = f"#{aid}"
                async with page.expect_download(timeout=30000) as dl_info:
                    await page.locator(sel).first.click()
            else:
                async with page.expect_download(timeout=30000) as dl_info:
                    await consent_anchor.click()
            download = await dl_info.value
            filename = f"{inward_text}_consent_{int(time.time()*1000)}.pdf"
            filepath = os.path.join(self.download_dir, sanitize_filename(filename))
            await download.save_as(filepath)
            logger.info(f"Saved Consent as: {filepath}")
            return filepath
        except PlaywrightTimeoutError:
            msg = f"Consent click did not trigger a Playwright download (timeout)."
            logger.warning(msg)
            append_error_log(msg, inward_text)
            return None
        except Exception as e:
            msg = f"Error downloading Consent: {e}"
            logger.error(msg)
            append_error_log(msg, inward_text)
            return None

    async def download_uploaded(self, page: Page, context: BrowserContext, uploaded_anchor, inward_text: str) -> List[str]:
        saved_files: List[str] = []
        try:
            logger.info(f"Clicking Uploaded Doc link for Inward: {inward_text}")
            aid = await uploaded_anchor.get_attribute("id")
            if aid:
                sel = f"#{aid}"
                try:
                    async with page.expect_navigation(timeout=20000):
                        await page.locator(sel).first.click()
                except PlaywrightTimeoutError:
                    logger.debug("uploaded anchor navigation timed out; continuing.")
            else:
                try:
                    async with page.expect_navigation(timeout=20000):
                        await uploaded_anchor.click()
                except PlaywrightTimeoutError:
                    logger.debug("uploaded anchor navigation timed out; continuing.")

            # wait for GridView1 (intermediate listing)
            try:
                await page.wait_for_selector("table#GridView1", timeout=15000)
            except PlaywrightTimeoutError:
                msg = "Intermediate GridView1 not found after clicking uploaded link."
                logger.warning(msg)
                append_error_log(msg, inward_text)
                await self._safe_go_back(page, context, times=1)
                return saved_files

            final_anchors = await page.query_selector_all("#GridView1 a")
            if not final_anchors:
                final_anchors = await page.query_selector_all("table#GridView1 a")
            if not final_anchors:
                msg = "No final document links found in GridView1."
                logger.warning(msg)
                append_error_log(msg, inward_text)
                await self._safe_go_back(page, context, times=1)
                return saved_files

            logger.info(f"Found {len(final_anchors)} uploaded document link(s) to process.")

            # Process each document link separately with fresh re-queries
            for idx in range(len(final_anchors)):
                try:
                    # Re-query the GridView1 to get fresh anchors each time
                    current_anchors = await page.query_selector_all("#GridView1 a")
                    if not current_anchors:
                        current_anchors = await page.query_selector_all("table#GridView1 a")
                    
                    if idx >= len(current_anchors):
                        logger.warning(f"Document link #{idx+1} no longer available after re-query")
                        continue
                        
                    fa = current_anchors[idx]
                    fa_id = await fa.get_attribute("id")
                    if fa_id:
                        final_sel = f"#{fa_id}"
                        final_locator = page.locator(final_sel).first
                    else:
                        final_locator = fa

                    logger.info(f"Clicking final uploaded doc link #{idx+1}...")

                    # Try to capture a popup
                    popup_page = None
                    try:
                        async with page.expect_popup(timeout=20000) as pop_info:
                            if isinstance(final_locator, str):
                                await page.locator(final_locator).first.click()
                            else:
                                if hasattr(final_locator, "click"):
                                    await final_locator.click()
                                else:
                                    await fa.click()
                        popup_page = await pop_info.value
                    except PlaywrightTimeoutError:
                        # popup didn't open — try navigation in same tab
                        try:
                            async with page.expect_navigation(timeout=15000):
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
                            logger.warning(msg)
                            append_error_log(msg, inward_text)
                            continue

                    # attempt to detect pdf response by header OR by magic bytes
                    pdf_response = None
                    try:
                        def pdf_pred(r):
                            ct = (r.headers.get("content-type") or "")
                            if "pdf" in ct.lower():
                                return True
                            return False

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
                            if body[:4] == b"%PDF" or "pdf" in (pdf_response.headers.get("content-type") or "").lower():
                                fname = f"{inward_text}_uploaded_{idx}_{int(time.time()*1000)}.pdf"
                                saved = True
                                saved_path = await save_bytes_to_file(body, fname)
                                saved_files.append(saved_path)
                                logger.info(f"Saved Uploaded PDF #{idx} as: {saved_path}")
                        except Exception as e:
                            msg = f"Failed saving PDF #{idx}: {e}"
                            logger.error(msg)
                            append_error_log(msg, inward_text)

                    if not saved:
                        # fallback to direct GET of popup URL (or page URL)
                        try:
                            target_url = (popup_page.url if (popup_page and popup_page is not page) else page.url) or ""
                            if not target_url:
                                msg = "No URL available for fallback fetch."
                                logger.warning(msg)
                                append_error_log(msg, inward_text)
                            else:
                                logger.info(f"Attempting fallback direct request to URL: {target_url}")
                                cookies = await context.cookies()
                                cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                                headers = {
                                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
                                    "Accept": "application/pdf, */*; q=0.8",
                                    "Referer": page.url or self.base_url,
                                    "Cookie": cookie_header
                                }
                                resp = await context.request.get(target_url, headers=headers, timeout=60000)
                                if resp.ok:
                                    body = await resp.body()
                                    if body and body[:4] == b"%PDF":
                                        fname = f"{inward_text}_uploaded_{idx}_{int(time.time()*1000)}.pdf"
                                        saved_path = await save_bytes_to_file(body, fname)
                                        saved_files.append(saved_path)
                                        logger.info(f"(fallback) Saved Uploaded PDF #{idx} as: {saved_path}")
                                        saved = True
                                    else:
                                        ct = resp.headers.get("content-type")
                                        msg = f"Fallback HTTP fetch failed or not PDF (status {resp.status}, ct={ct})"
                                        logger.warning(msg)
                                        append_error_log(msg, inward_text)
                                else:
                                    msg = f"Fallback HTTP fetch returned non-ok status {resp.status}"
                                    logger.warning(msg)
                                    append_error_log(msg, inward_text)
                        except Exception as e:
                            msg = f"Fallback HTTP fetch error: {e}"
                            logger.error(msg)
                            append_error_log(msg, inward_text)

                    # close popup if separate
                    try:
                        if popup_page and popup_page is not page:
                            await popup_page.close()
                    except Exception:
                        pass

                    await asyncio.sleep(0.15)

                except Exception as e:
                    msg = f"Error processing final uploaded anchor #{idx+1}: {e}"
                    logger.error(msg)
                    append_error_log(msg, inward_text)
                    continue

            # after processing, go back once
            await self._safe_go_back(page, context, times=1)
            return saved_files

        except Exception as e:
            msg = f"Error in download_uploaded: {e}"
            logger.error(msg)
            append_error_log(msg, inward_text)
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
        # fallback reload
        try:
            logger.info("Fallback: reloading base page to restore state.")
            await page.goto(self.base_url, timeout=30000)
            try:
                await page.wait_for_selector("#dgPro", timeout=15000)
            except PlaywrightTimeoutError:
                logger.debug("dgPro not present after fallback reload.")
            return True
        except Exception as e:
            logger.error(f"Fallback reload failed: {e}")
            return False

    async def search_and_download(self, page: Page, context: BrowserContext, inward_no: str) -> bool:
        """
        Search for a specific inward number and download its documents.
        Returns True if successful, False otherwise.
        """
        try:
            # Navigate to base page
            logger.info(f"Searching for Inward No: {inward_no}")
            await page.goto(self.base_url, timeout=30000)
            
            # Wait for the search input field
            try:
                await page.wait_for_selector("#txt_idsrch", timeout=15000)
            except PlaywrightTimeoutError:
                logger.error("Search input field not found on page")
                append_error_log("Search input field not found on page", inward_no)
                return False

            # Clear and fill the search input
            await page.fill("#txt_idsrch", inward_no)
            
            # Trigger the onchange event to perform the search
            logger.info("Triggering search via onchange event...")
            await page.evaluate("document.getElementById('txt_idsrch').onchange()")
            
            # Wait for page to reload with results
            try:
                await page.wait_for_selector("#dgPro", timeout=15000)
            except PlaywrightTimeoutError:
                logger.error("Results table not found after search")
                append_error_log("Results table not found after search", inward_no)
                return False

            # Get data rows from the results
            rows = await get_data_rows(page)
            if not rows:
                logger.warning(f"No results found for Inward No: {inward_no}")
                print(f"❌ No results found for Inward No: {inward_no}")
                return False

            if len(rows) > 1:
                logger.warning(f"Multiple results found for Inward No: {inward_no}, processing first one")

            # Process the first (and hopefully only) result
            row = rows[0]
            cells = await row.query_selector_all("td")
            
            # Verify this is the correct record by checking the inward number
            actual_inward = ""
            try:
                if len(cells) > 0:
                    actual_inward = (await cells[0].inner_text()).strip()
            except Exception:
                pass

            logger.info(f"Processing record with Inward: {actual_inward}")

            # Find download links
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

            # Download documents
            consent_path = None
            uploaded_paths = []

            if consent_link:
                consent_path = await self.download_consent(page, consent_link, inward_no)
            else:
                logger.warning("No consent link found")

            if uploaded_link:
                # Re-query the row to avoid stale element issues
                fresh_rows = await get_data_rows(page)
                if fresh_rows:
                    fresh_row = fresh_rows[0]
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
                        uploaded_paths = await self.download_uploaded(page, context, uploaded_anchor, inward_no)
                    else:
                        logger.warning("Uploaded anchor not found in fresh row")
                else:
                    logger.warning("Row disappeared before processing uploaded link")
            else:
                logger.warning("No uploaded link found")

            # Report results
            success = consent_path is not None or len(uploaded_paths) > 0
            if success:
                print(f"✅ Successfully downloaded documents for Inward No: {inward_no}")
                if consent_path:
                    print(f"   📄 Consent: {os.path.basename(consent_path)}")
                for i, path in enumerate(uploaded_paths, 1):
                    print(f"   📎 Uploaded Doc #{i}: {os.path.basename(path)}")
            else:
                print(f"❌ Failed to download any documents for Inward No: {inward_no}")

            return success

        except Exception as e:
            msg = f"Error in search_and_download: {e}"
            logger.error(msg)
            append_error_log(msg, inward_no)
            print(f"❌ Error occurred while processing Inward No: {inward_no}")
            return False

    async def run_interactive(self):
        """Run the interactive command-line interface."""
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=False)  # Set to True for production
            context = await browser.new_context(accept_downloads=True)
            page = await context.new_page()

            print("🚀 Karnataka Document Downloader")
            print("=" * 50)
            print(f"📁 Downloads will be saved to: {DOWNLOAD_DIR}")
            print()

            try:
                while True:
                    try:
                        inward_no = input("Please enter an Inward No. to download documents (or type 'exit' to quit): ").strip()
                        
                        if inward_no.lower() in ['exit', 'quit', 'q']:
                            print("👋 Goodbye!")
                            break
                        
                        if not inward_no:
                            print("⚠️  Please enter a valid Inward No.")
                            continue

                        print(f"🔍 Searching for Inward No: {inward_no}...")
                        success = await self.search_and_download(page, context, inward_no)
                        
                        if not success:
                            print("💡 Please check the Inward No. and try again.")
                        
                        print()  # Add spacing between iterations
                        
                    except KeyboardInterrupt:
                        print("\n👋 Interrupted by user. Goodbye!")
                        break
                    except Exception as e:
                        logger.error(f"Unexpected error in interactive loop: {e}")
                        print(f"❌ An unexpected error occurred: {e}")
                        print("🔄 Continuing with next request...\n")

            finally:
                await context.close()
                await browser.close()


# ---------- Entry Point ----------
def main():
    """Main entry point for the script."""
    downloader = KarnatakaOnDemandDownloader()
    asyncio.run(downloader.run_interactive())


if __name__ == "__main__":
    main()