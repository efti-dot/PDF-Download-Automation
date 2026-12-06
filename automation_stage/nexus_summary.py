import os
import re
import sys

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

from nexus_login import LoginError, get_logged_in_context, login, screenshot

SUMMARY = {
    "manifests_url": "https://network.infornexus.com/en/trade/PackingPlanManifestsView.jsp",
    "po_input_selector": "input[name='InProgressManifestsPageManagerpoNumberFilter']",
    "apply_selector": "input.styledActionButton[value='Apply']",
    "result_link_selector": ("td.listtablecell a[href*='ShipmentManifestPageResolver']"
                             "[href*='destination=PackingPlanManifest']"),
    "summary_header_selector": "td.reviewtableinnerheadercellsmall",
    "active_status": "active",
    "timeout_ms": 20_000,
}

# Excel columns
TOTAL_COLUMNS = ["Item Qty", "Pkg Count", "Net Net", "Net", "Gross",
                 "Weight Unit", "Vol", "Vol Unit"]


_TOTALS_JS = """
() => {
    const heads = [...document.querySelectorAll('td.reviewtableinnerheadercellsmall')];
    const itemQty = heads.find(td => td.innerText.trim() === 'Item Qty');
    if (!itemQty) return null;
    const headerRow = itemQty.closest('tr');
    const table = headerRow.closest('table');
    const headers = [...headerRow.cells].map(c => c.innerText.trim());
    for (const row of table.rows) {
        const cells = [...row.cells].map(c => c.innerText.trim());
        const i = cells.indexOf('Totals');
        if (i >= 0) {
            return {headers: headers.slice(headers.indexOf('Item Qty')),
                    values: cells.slice(i + 1)};
        }
    }
    return {headers: headers, values: null};
}
"""

_ROW_JS = """
(a) => {
    const row = a.closest('tr');
    const table = row ? row.closest('table') : null;
    const cells = row ? [...row.cells].map(c => c.innerText.trim()) : [];
    let idx = -1;
    if (table) {
        for (const r of table.rows) {
            const heads = [...r.cells].map(c => c.innerText.trim());
            const i = heads.indexOf('Status');
            if (i >= 0) { idx = i; break; }
        }
    }
    return {plan: a.innerText.trim(), url: a.href, row: row ? row.innerText : '',
            status: (idx >= 0 && idx < cells.length) ? cells[idx] : null, cells: cells};
}
"""


class ManifestsPageError(Exception):
    """The Packing Plan Manifests page (with the PO filter box) could not be opened."""


def _filter_visible(page: Page, timeout_ms: int) -> bool:
    try:
        page.wait_for_selector(SUMMARY["po_input_selector"], state="visible", timeout=timeout_ms)
        return True
    except PWTimeout:
        return False


def open_manifests_page(page: Page) -> None:
    """Go to the manifests page. If the session ended: logs in again when a password
    is available, otherwise login() raises SessionExpiredError."""
    page.goto(SUMMARY["manifests_url"], wait_until="domcontentloaded")
    if _filter_visible(page, SUMMARY["timeout_ms"]):     # long wait
        return

    login(page, os.getenv("NEXUS_USERNAME", ""), os.getenv("NEXUS_PASSWORD", ""))
    page.goto(SUMMARY["manifests_url"], wait_until="domcontentloaded")
    if _filter_visible(page, SUMMARY["timeout_ms"]):
        return

    screenshot(page, "manifests_page_failed")
    raise ManifestsPageError(
        "The Packing Plan Manifests page did not open "
        f"(ended on: {page.url}). The account may have no access to it."
    )


def _apply_button(page: Page):
    """The Apply button in the same form as the PO box (the page may have several)."""
    form = page.locator("form").filter(has=page.locator(SUMMARY["po_input_selector"]))
    scope = form.first if form.count() else page
    return scope.locator(SUMMARY["apply_selector"]).first


def _status_of(info: dict) -> str:
    if info.get("status"):
        return info["status"].strip()
    for cell in info.get("cells", []):
        if cell.strip().lower() in ("active", "pending"):
            return cell.strip()
    return ""


def find_active_plans(page: Page, po_id: str) -> dict:
    po_id = po_id.strip()
    timeout = SUMMARY["timeout_ms"]

    page.locator(SUMMARY["po_input_selector"]).first.fill(po_id)

    reloaded = True
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout):
            _apply_button(page).click()
    except PWTimeout:
        reloaded = False          # the table may have refreshed without a page load

    links = page.locator(SUMMARY["result_link_selector"])
    try:
        links.first.wait_for(state="visible", timeout=timeout)
    except PWTimeout:
        screenshot(page, f"summary_{po_id}_no_result")
        return {"status": "not_found",
                "note": "No result for this PO on the Packing Plans page."}

    rows = [links.nth(i).evaluate(_ROW_JS) for i in range(links.count())]

    po_alone = re.compile(rf"(?<!\d){re.escape(po_id)}(?!\d)")
    mine = [r for r in rows if po_alone.search(r.get("row") or "")]
    if not mine:
        if not reloaded:
            screenshot(page, f"summary_{po_id}_not_filtered")
            return {"status": "not_found",
                    "note": "The result table did not refresh for this PO."}
        mine = rows   # page filtered

    active, skipped = [], {}
    for r in mine:
        status = _status_of(r)
        if status.lower() == SUMMARY["active_status"]:
            active.append({"plan": r["plan"], "url": r["url"]})
        else:
            key = status or "unknown"
            skipped[key] = skipped.get(key, 0) + 1

    if not active:
        what = ", ".join(f"{n} {s}" for s, n in skipped.items())
        return {"status": "no_active",
                "note": f"No Active packing plan for this PO (found: {what})."}
    return {"status": "found", "plans": active, "skipped": skipped}


def _num(text: str):
    """'1,234' -> 1234, '11.02' -> 11.02, 'KG' -> 'KG'."""
    s = text.replace(",", "").strip()
    try:
        return int(s) if s.lstrip("-").isdigit() else float(s)
    except ValueError:
        return text.strip()


def read_plan_totals(page: Page, po_id: str, plan: dict) -> tuple:
    tag = f"{po_id}_{plan['plan']}"
    page.goto(plan["url"], wait_until="domcontentloaded")
    try:
        page.locator(SUMMARY["summary_header_selector"], has_text="Item Qty").first.wait_for(
            state="visible", timeout=SUMMARY["timeout_ms"])
    except PWTimeout:
        screenshot(page, f"summary_{tag}_no_table")
        return None, "PO Summary table not found on the page."

    data = page.evaluate(_TOTALS_JS)
    if not data or not data.get("values"):
        screenshot(page, f"summary_{tag}_no_totals")
        return None, "PO Summary table found, but no 'Totals' row."

    values = data["values"][:len(TOTAL_COLUMNS)]
    if len(values) < len(TOTAL_COLUMNS):
        screenshot(page, f"summary_{tag}_short_totals")
        return None, f"Totals row has {len(values)} values, expected {len(TOTAL_COLUMNS)}."

    return {col: _num(v) for col, v in zip(TOTAL_COLUMNS, values)}, None


def collect_po_summary(page: Page, po_id: str) -> dict:
    po_id = po_id.strip()
    found = find_active_plans(page, po_id)
    if found["status"] != "found":
        return {"po": po_id, "status": found["status"], "note": found["note"]}

    done, failed = [], []
    for plan in found["plans"]:
        totals, err = read_plan_totals(page, po_id, plan)
        if totals:
            done.append({"plan": plan["plan"], "totals": totals})
        else:
            failed.append(f"plan {plan['plan']}: {err}")

    skipped = ", ".join(f"{n} {s}" for s, n in found["skipped"].items())
    if not done:
        return {"po": po_id, "status": "error", "note": "; ".join(failed)}

    parts = [f"Plan {d['plan']}: Qty {d['totals']['Item Qty']}, "
             f"Pkgs {d['totals']['Pkg Count']}, "
             f"Gross {d['totals']['Gross']} {d['totals']['Weight Unit']}, "
             f"Vol {d['totals']['Vol']} {d['totals']['Vol Unit']}" for d in done]
    note = " | ".join(parts)
    if skipped:
        note += f" (skipped: {skipped})"
    if failed:
        note += f" (not read: {'; '.join(failed)})"
    return {"po": po_id, "status": "done", "plans": done, "note": note}


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    po_id = args[0] if args else input("PO id: ")
    headless = "--headless" in sys.argv

    with sync_playwright() as p:
        try:
            browser, context, page = get_logged_in_context(p, headless=headless)
        except LoginError as e:
            print(f"[error] {e}")
            sys.exit(1)

        try:
            open_manifests_page(page)
            result = collect_po_summary(page, po_id)
        except (ManifestsPageError, LoginError) as e:
            result = {"po": po_id, "status": "error", "note": str(e)}
        print(f"[summary] {result}")

        if not headless:
            input("Press Enter to close the browser...")
        browser.close()   # python automation_stage/nexus_summary.py 62474769
