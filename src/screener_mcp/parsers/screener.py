"""
Parse Screener.in stock screener / search results.

Endpoints:
  Search:   GET /api/company/search/?q=<query>
            Returns JSON: [{"id": ..., "name": "...", "url": "..."}, ...]

  Screen:   GET /api/screen/?query=<query>&order=&sort=
            Returns HTML table of matching companies with metrics.

  Explore:  GET /explore/  — curated pre-built screens
"""

import re
from bs4 import BeautifulSoup


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def parse_screen_results(html: str) -> dict:
    """
    Parse the stock screener results page.
    Returns company list with available columns.
    """
    soup = BeautifulSoup(html, "lxml")

    # Count is in <div class="sub">850 results found: ...</div>
    result_count = "unknown"
    for div in soup.find_all("div", class_="sub"):
        text = _clean(div.get_text())
        if "result" in text.lower():
            result_count = text
            break

    table = soup.find("table", class_="data-table")
    if not table:
        table = soup.find("table", id="data-table")
    if not table:
        table = soup.find("table", class_=lambda c: c and "data" in str(c))

    total_results, total_pages = _parse_counts(result_count)

    if not table:
        return {"count": result_count, "companies": [], "columns": [],
                "total_results": total_results, "total_pages": total_pages}

    # Headers are in the first <tr> using <th> tags (no <thead>)
    all_rows = table.find_all("tr")
    if not all_rows:
        return {"count": result_count, "companies": [], "columns": [],
                "total_results": total_results, "total_pages": total_pages}

    header_row = all_rows[0]
    headers = []
    for th in header_row.find_all("th"):
        a_tag = th.find("a")
        label = th.get("data-tooltip") or (a_tag.get_text(strip=True) if a_tag else _clean(th.get_text()))
        headers.append(_clean(label))

    # Data rows have data-row-company-id attribute
    companies = []
    for tr in all_rows[1:]:
        if not tr.get("data-row-company-id"):
            continue
        cells = tr.find_all("td")
        if not cells:
            continue
        row = {"_company_id": tr.get("data-row-company-id")}
        for i, h in enumerate(headers):
            cell = cells[i] if i < len(cells) else None
            if cell:
                a_tag = cell.find("a")
                if a_tag:
                    row[h] = _clean(a_tag.get_text())
                    row["_url"] = a_tag.get("href", "")
                else:
                    row[h] = _clean(cell.get_text())
        companies.append(row)

    return {
        "count": result_count,
        "columns": headers,
        "companies": companies,
        "total_results": total_results,
        "total_pages": total_pages,
    }


def _parse_counts(text: str) -> tuple[int | None, int | None]:
    """'850 results found: Showing page 1 of 34' → (850, 34)."""
    results = re.search(r"([\d,]+)\s+results?", text or "")
    pages = re.search(r"page\s+\d+\s+of\s+(\d+)", text or "", re.I)
    return (
        int(results.group(1).replace(",", "")) if results else None,
        int(pages.group(1)) if pages else None,
    )


_BASE = "https://www.screener.in"
_SCREEN_HREF_RE = re.compile(r"^/screens/(\d+)/([^/?#]+)/?$")


def _canonical_url(soup) -> str | None:
    link = soup.find("link", rel="canonical", href=True)
    return link.get("href") if link else None


def _number(text: str):
    """Indian-formatted number ('14,54,911', '63.3') → int/float, or None."""
    cleaned = _clean(text).replace(",", "")
    if not cleaned:
        return None
    try:
        return int(cleaned) if re.fullmatch(r"-?\d+", cleaned) else float(cleaned)
    except ValueError:
        return None


def _company_cell(cell) -> dict:
    """Company link details from the first cell of a deals / shareholding row."""
    a = cell.find("a", href=True)
    if not a:
        name = _clean(cell.get_text(" ")) or None
        return {"company": name, "symbol": None, "company_url": None}
    href = a.get("href", "")
    match = re.match(r"^/company/([^/]+)/", href)
    return {
        "company": _clean(a.get_text(" ")) or None,
        "symbol": match.group(1) if match else None,
        "company_url": f"{_BASE}{href}" if href.startswith("/") else href or None,
    }


def parse_saved_screens(html: str):
    """Parse the 'Your screens' card on Screener.in /explore/.

    Returns a list of {id, name, description, slug, url}; [] when the card
    exists but has no screens; None when the card is absent (logged out or the
    page layout changed)."""
    soup = BeautifulSoup(html, "lxml")
    card = None
    for heading in soup.find_all(["h2", "h3"]):
        if _clean(heading.get_text(" ")).lower() == "your screens":
            card = heading.find_parent("div", class_="card") or heading.parent
            break
    if card is None:
        return None

    screens = []
    seen = set()
    for a in card.select("a.screen-item[href]"):
        match = _SCREEN_HREF_RE.match(a.get("href", ""))
        if not match:
            continue
        sid, slug = match.group(1), match.group(2)
        if sid in seen:
            continue
        seen.add(sid)
        title_el = a.find(class_="font-weight-500") or a.find("div")
        desc_el = a.find("p")
        screens.append({
            "id": int(sid),
            "name": _clean(title_el.get_text(" ")) if title_el else None,
            "description": (_clean(desc_el.get_text(" ")) or None) if desc_el else None,
            "slug": slug,
            "url": f"{_BASE}/screens/{sid}/{slug}/",
        })
    return screens


def parse_saved_screen(html: str) -> dict:
    """Parse a saved screen page (/screens/<id>/<slug>/): metadata, query and
    result count. Missing parts are None."""
    soup = BeautifulSoup(html, "lxml")
    info = soup.find(id="screen-info")
    sid = info.get("data-screen-id") if info else None
    heading = info.find("h1") if info else None
    name = _clean(heading.get_text(" ")) if heading else None

    description = author = None
    card = info.find_parent("div", class_="card") if info else None
    if card:
        author_link = card.find("a", href=re.compile(r"^/user/"))
        if author_link:
            author = _clean(author_link.get_text(" ")) or None
            meta_p = author_link.find_parent("p")
            holder = meta_p.parent if meta_p else None
            if holder:
                for p in holder.find_all("p"):
                    if p is meta_p:
                        break
                    if "sub" not in (p.get("class") or []):
                        text = _clean(p.get_text(" "))
                        if text:
                            description = text
        if description is None:
            for p in card.find_all("p"):
                if "sub" in (p.get("class") or []):
                    continue
                text = _clean(p.get_text(" "))
                if text and "results found" not in text.lower():
                    description = text
                    break

    query_el = soup.find(id="query-builder")
    query = query_el.get_text().strip() if query_el else None

    result_text = ""
    for div in soup.find_all(class_="sub"):
        text = _clean(div.get_text(" "))
        if re.search(r"\bresults?\s+found\b", text, re.I):
            result_text = text
            break
    total_results, total_pages = _parse_counts(result_text)

    url = _canonical_url(soup)
    slug = None
    if url:
        match = re.search(r"/screens/(\d+)/([^/?#]+)/?", url)
        if match:
            slug = match.group(2)
            if sid is None:
                sid = match.group(1)

    return {
        "id": int(sid) if sid and str(sid).isdigit() else None,
        "name": name,
        "description": description,
        "author": author,
        "query": query or None,
        "results_count": total_results,
        "results_pages": total_pages,
        "slug": slug,
        "url": url,
    }


def parse_save_screen_form(html: str) -> dict | None:
    """Parse Screener's save/edit screen form (/screen/save/).

    Returns the hidden fields and current values (name, description, public
    checkbox, CSRF token) plus any validation errors after a failed POST."""
    soup = BeautifulSoup(html, "lxml")
    form = None
    for candidate in soup.find_all("form"):
        if (candidate.get("method") or "").lower() != "post":
            continue
        if candidate.find("input", {"name": "query"}) and candidate.find("input", {"name": "name"}):
            form = candidate
            break
    if form is None:
        return None

    csrf = ""
    hidden = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if not name:
            continue
        if name == "csrfmiddlewaretoken":
            csrf = inp.get("value", "")
        elif (inp.get("type") or "").lower() == "hidden":
            hidden[name] = inp.get("value", "")

    name_input = form.find("input", {"name": "name"})
    desc_input = form.find("textarea", {"name": "description"})
    public_input = form.find("input", {"name": "public"})

    errors = []
    for el in form.select(".errorlist"):
        items = el.find_all("li") or [el]
        for item in items:
            msg = _clean(item.get_text(" "))
            if msg:
                errors.append(msg)

    return {
        "csrf_token": csrf,
        "hidden_fields": hidden,
        "name": (name_input.get("value", "") if name_input else "").strip(),
        "description": (desc_input.get_text().strip() if desc_input else ""),
        "public": bool(public_input and public_input.has_attr("checked")),
        "errors": errors,
    }


def parse_investor_page(html: str) -> dict:
    """Parse a Screener.in investor page (/people/<id>/<slug>/).

    Tables that are absent from the page come back as None (unknown), empty
    tables as [] (known empty). Blank shareholding cells are omitted rather
    than turned into zero."""
    soup = BeautifulSoup(html, "lxml")
    main = soup.find("main") or soup
    heading = main.find("h1")
    name = _clean(heading.get_text(" ")) if heading else None
    url = _canonical_url(soup)
    people_id = slug = None
    if url:
        match = re.search(r"/people/(\d+)(?:/([^/?#]+))?/?", url)
        if match:
            people_id = int(match.group(1))
            slug = match.group(2)

    following = None
    if main.find(attrs={"formaction": re.compile(r"/people/unfollow-")}):
        following = True
    elif main.find(attrs={"formaction": re.compile(r"/people/follow-")}):
        following = False

    def deal_table(section_id: str):
        section = main.find(id=section_id)
        if section is None:
            return None
        table = section.find("table")
        if table is None:
            return None
        tbody = table.find("tbody")
        rows = tbody.find_all("tr") if tbody else table.find_all("tr")[1:]
        deals = []
        for tr in rows:
            cells = tr.find_all("td")
            if len(cells) < 4:
                continue
            company_cell = cells[0]
            date_span = company_cell.find("span")
            raw_action = _clean(cells[1].get_text(" "))
            low = raw_action.lower()
            action = "buy" if low.startswith("b") else "sell" if low.startswith("s") else (raw_action or None)
            deals.append({
                **_company_cell(company_cell),
                "date": _clean(date_span.get_text(" ")) if date_span else None,
                "action": action,
                "quantity": _number(cells[2].get_text()),
                "price": _number(cells[3].get_text()),
            })
        return deals

    shareholdings_section = main.find(id="shareholdings")
    mid_quarter = None
    if shareholdings_section is not None:
        mid_quarter = []
        for div in shareholdings_section.find_all("div"):
            classes = div.get("class") or []
            if "sub" not in classes:
                continue
            if "mid-quarter" not in _clean(div.get_text(" ")).lower():
                continue
            for li in div.find_all("li"):
                text = _clean(li.get_text(" "))
                match = re.search(r"([\d.]+)\s*%\s*\(([^)]+)\)", text)
                info = _company_cell(li)
                mid_quarter.append({
                    "company": info["company"],
                    "symbol": info["symbol"],
                    "company_url": info["company_url"],
                    "percent": float(match.group(1)) if match else None,
                    "date": match.group(2) if match else None,
                })
            break

    def shp_table(div_id: str):
        container = main.find(id=div_id)
        if container is None:
            return None
        table = container.find("table")
        if table is None:
            return None
        all_rows = table.find_all("tr")
        if not all_rows:
            return None
        header_cells = all_rows[0].find_all(["th", "td"])
        periods = [_clean(cell.get_text(" ")) for cell in header_cells[1:]]
        tbody = table.find("tbody")
        rows = tbody.find_all("tr") if tbody else all_rows[1:]
        companies = []
        for tr in rows:
            cells = tr.find_all("td")
            if not cells:
                continue
            info = _company_cell(cells[0])
            values = {}
            for period, cell in zip(periods, cells[1:]):
                text = _clean(cell.get_text(" "))
                if not period or not text:
                    continue
                number = _number(text)
                if number is not None:
                    values[period] = number
            if not values:
                continue
            latest_period = periods[-1] if periods else None
            previous_period = periods[-2] if len(periods) >= 2 else None
            companies.append({
                **info,
                "percent_by_period": values,
                "latest_period": latest_period,
                "latest_percent": values.get(latest_period) if latest_period else None,
                "previous_percent": values.get(previous_period) if previous_period else None,
            })
        return {"periods": periods, "companies": companies}

    return {
        "people_id": people_id,
        "name": name,
        "slug": slug,
        "url": url,
        "is_following": following,
        "bulk_deals": deal_table("bulk-deals"),
        "block_deals": deal_table("block-deals"),
        "mid_quarter_filings": mid_quarter,
        "quarterly_shareholding": shp_table("quarterly-shp"),
        "yearly_shareholding": shp_table("yearly-shp"),
    }
