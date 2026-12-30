"""Read-only public teacher-vacancy browser monitor. No login, no applications."""
import argparse, datetime as dt, hashlib, json, os, re, sys, time
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

URL = "https://bewerbung.bildung.gv.at/app/portal/#/app/bewo/jobs"
STATES = ("Wien", "Niederösterreich", "Burgenland")
CATEGORY = "Weiterführende höhere Schulen (AHS/BMHS)"
ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
COUNT = re.compile(r"^\s*([\d.\s]+)\s+Suchtreffer\s*$", re.I)

def clean(text):
    return " ".join((text or "").split())

def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()

def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    tmp.replace(path)

def load_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

def browser_options():
    args = {"headless": True}
    if os.getenv("CHROMIUM_PATH"):
        args["executable_path"] = os.environ["CHROMIUM_PATH"]
    return args

def combo(page, token):
    return page.locator(f'ng-select[id*="{token}"]')

def options(page, token):
    c = combo(page, token)
    c.locator('[role="combobox"]').click()
    panel = page.locator("ng-dropdown-panel:visible")
    panel.wait_for(state="visible", timeout=20000)
    # Options are asynchronous. Empty or unexpected markup must fail closed.
    panel.locator('[role="option"], .ng-option').first.wait_for(state="visible", timeout=20000)
    opts = [clean(x) for x in panel.locator('[role="option"], .ng-option').all_inner_texts()]
    return c, panel, opts

def choose(c, panel, value):
    target = panel.get_by_text(value, exact=True)
    if target.count() != 1:
        raise RuntimeError(f"Option nicht eindeutig: {value}")
    target.click()
    label = c.locator(".ng-value-label")
    if clean(label.inner_text()) != value:
        raise RuntimeError(f"Auswahl nicht bestätigt: {value}")

def close_options(c):
    c.locator('[role="combobox"]').press("Escape")

def search(page):
    loc = page.locator(".announcement-list-result-count")
    old = loc.element_handle(timeout=1000) if loc.count() else None
    page.get_by_role("button", name=re.compile(r"Suchen\s*$", re.I)).click()
    if old:
        # Never mistake the previous broad search for the new filtered response.
        old.wait_for_element_state("hidden", timeout=45000)
    loc.wait_for(state="visible", timeout=45000)
    page.get_by_role("button", name=re.compile(r"Suchen\s*$", re.I)).wait_for(state="visible", timeout=45000)
    text = clean(loc.inner_text())
    m = COUNT.fullmatch(text)
    if not m:
        raise RuntimeError(f"Unbekannter Trefferstatus: {text[:120]!r}")
    return int(re.sub(r"\D", "", m.group(1)))

def read_cards(page, cards=None):
    if cards is None:
        cards=page.locator(".card.announcement")
    return cards.evaluate_all("""cards => cards.flatMap(card => {
      const header = card.querySelector('.card-header')?.innerText || '';
      const category = card.querySelector(".nnouncement-header-title-link-text")?.innerText.trim() || header.split('\\n').map(s=>s.trim()).find(Boolean) || '';
      const deadline = header.match(/(\\d{2}\\.\\d{2}\\.\\d{4})\\s*-\\s*(\\d{2}\\.\\d{2}\\.\\d{4})/);
      const referenceText = card.querySelector(".announcement-reference")?.innerText.trim();
      const ref = header.match(/(?:Ausschreibung\\s+)?(BMB-\\d{2}-\\d+|\\d+\\/\\d+-[^\\n]+|\\d{4}-[\\d.]+)/);
      return Array.from(card.querySelectorAll('.job-item')).map((job, index) => {
        const content = job.querySelector('.job-item-content');
        const school = content?.querySelector('a');
        const heading = content?.querySelector('.job-item-content-header');
        const pairs = [];
        for (const dl of job.querySelectorAll('dl')) {
          for (const term of dl.querySelectorAll('dt')) {
            let val=term.nextElementSibling;
            if (val?.tagName==='DD') pairs.push({field:term.innerText.trim(),value:val.innerText.trim()});
          }
        }
        // Only vacancy-specific publicly displayed data; omit generic announcement prose.
        return {category, reference:referenceText||ref?.[1]?.trim()||header.split('\\n').slice(0,4).join(' ').trim(),
          application_start:deadline?.[1]||null, application_end:deadline?.[2]||null,
          school:school?.innerText.trim()||'', school_url:school?.href||null,
          position:heading?.innerText.trim()||'', details:job.innerText.trim(), fields:pairs,
          portal_url:'https://bewerbung.bildung.gv.at/app/portal/#/app/bewo/jobs', occurrence:index};
      });
    })""")

def full_list(page, total):
    if total == 0:
        return []
    scroller = page.locator(".announcement-list-result-items")
    scroller.wait_for(state="visible", timeout=30000)
    # Use a larger viewport so more virtualized groups can coexist on screen.
    page.set_viewport_size({"width":1440,"height":min(24000,max(1000,total*1200))})
    time.sleep(1.0)
    found = {}
    unchanged = 0
    last_count = -1
    def collect(cards=None, group_index=None):
        for job in read_cards(page, cards):
            if not job["school"] or not job["position"]:
                raise RuntimeError("Stellenkarte unvollständig (Schule/Position)")
            key = hashlib.sha256(json.dumps([job["reference"], job["school"], job["position"], job["occurrence"], job["details"]], ensure_ascii=False).encode()).hexdigest()
            scan_key=(group_index,job["occurrence"]) if group_index is not None else key
            found[scan_key] = dict(job,id=key)
        if group_index is None and len(found)>total:
            raise RuntimeError(f"Mehr Karten als Treffer: {len(found)}/{total}")
    # Each virtualized portal card has a persistent wrapper, but its contents
    # exist only when it intersects the viewport. Visit every wrapper in order.
    wrappers=scroller.locator("intercom-announcement-item")
    if wrappers.count():
        group_count=wrappers.count()
        for i in range(group_count):
            item=wrappers.nth(i)
            # The custom wrapper has no CSS box; scroll its real card element.
            card=item.locator(".card.announcement")
            # Rendering/unrendering other cards changes the target's position.
            # Repeat the ordinary scroll after each reflow until its content appears.
            for attempt in range(12):
                if item.locator(".job-item").count():
                    break
                card.evaluate("""el => {
                  const parent=el.closest('.announcement-list-result-items');
                  const bounds=parent.getBoundingClientRect(), rect=el.getBoundingClientRect();
                  parent.scrollTop += rect.top - bounds.top - Math.min(300,parent.clientHeight * 0.3);
                }""")
                time.sleep(0.35)
                if item.locator(".job-item").count():
                    break
            else:
                raise RuntimeError(f"Gruppe {i+1}/{group_count} nach Scrollen nicht geladen")
            badge=card.locator(".announcement-header-title-link-count")
            badge.wait_for(state="attached",timeout=10000)
            raw=clean(badge.inner_text())
            title=badge.get_attribute("aria-label") or badge.get_attribute("title") or ""
            m=re.search(r"[0-9]+",raw) or re.search(r"[0-9]+",title)
            if not m:
                raise RuntimeError(f"Keine angegebene Stellenzahl in Gruppe {i+1}: {raw!r} / {title!r}")
            declared=int(m.group(0))
            before=len(found)
            collect(card,i)
            if len(found)-before!=declared:
                raise RuntimeError(f"Gruppe {i+1}: {len(found)-before}/{declared} Stellen")
        if wrappers.count()==group_count and (group_count==total or len(found)==total):
            return list(found.values())
        raise RuntimeError(f"Trefferabgleich: {group_count} Gruppen, {len(found)} Stellen, {total} Suchtreffer")
    else:
        # Legacy/simple infinite-scroll list (also exercised by local fixtures).
        for _ in range(120):
            collect()
            if len(found)==total:
                return list(found.values())
            unchanged=unchanged+1 if len(found)==last_count else 0
            last_count=len(found)
            if unchanged>=8:
                break
            scroller.evaluate("(el) => { el.scrollTop = Math.min(el.scrollHeight, el.scrollTop + Math.max(100, el.clientHeight * 0.8)); }")
            time.sleep(0.35 if unchanged<3 else 1.0)
    raise RuntimeError(f"Ergebnisliste unvollständig: {len(found)}/{total} Stellen")

def is_teaching_target(category):
    normalized=category.casefold().replace(" ","")
    return "ahs/bmhs" in normalized or "bmhs" in normalized or normalized=="ahs"

def known_other_category(category):
    normalized=category.casefold()
    return any(x in normalized for x in ("verwaltungspersonal","pflichtschulen","berufsschulen","(aps)","(bs)")) or normalized.strip() in ("aps","bs")

def get_search_payload(responses, start, ui_count):
    for response in reversed(responses[start:]):
        p=urlsplit(response.url)
        if p.hostname=="bewerbung.bildung.gv.at" and p.path=="/host/bewo/api/v1/query/anon":
            if response.status!=200:
                raise RuntimeError(f"Portal-Antwort HTTP {response.status}")
            data=response.json()
            items=data.get("items")
            if not isinstance(items,list):
                raise RuntimeError("Suchantwort ohne gültige Ausschreibungsliste")
            if len(items)!=ui_count:
                raise RuntimeError(f"UI/JSON-Abgleich: {ui_count} Treffer, {len(items)} Gruppen")
            return items
    raise RuntimeError("Keine JSON-Suchantwort des Portals empfangen")

def decode_groups(items):
    groups=[]
    for group in items:
        d=group.get("data")
        if not isinstance(d,dict) or not isinstance(group.get("jobs"),list):
            raise RuntimeError("Unbekannte Ausschreibungsstruktur")
        typ=d.get("announcementType") or {}
        category=clean(typ.get("name") or typ.get("shortName"))
        if not category or not group.get("id"):
            raise RuntimeError("Ausschreibung ohne Kategorie/ID")
        jobs=[]
        for job in group["jobs"]:
            school=job.get("school") or {}
            if not (job.get("id") and school.get("displayName")):
                raise RuntimeError("Stelle ohne ID/Schule")
            # Whitelist only public vacancy fields; ignore general prose and other fields.
            subjects=[{k:v for k,v in x.items() if k in ("id","name","displayName","hours","hoursKind","totalHours","subjectId","shortName")} for x in (job.get("subjects") or []) if isinstance(x,dict)]
            entry={"category":category,"category_short":typ.get("shortName"),"reference":d.get("referenceNumber"),"application_start":d.get("validFrom"),"application_end":d.get("validTo"),"school":school["displayName"],"school_url":school.get("link"),"city":school.get("city"),"position":job.get("displayName"),"subjects":subjects,"min_salary":job.get("minSalary"),"total_hours":job.get("totalHours"),"hours_kind":job.get("totalHoursKind"),"tags":job.get("tags"),"start":job.get("from"),"end":job.get("to"),"additional_info":job.get("additionalInfo"),"additional_qualifications":job.get("additionalQualifications"),"source_job_id":job["id"],"portal_url":URL}
            entry["id"]=hashlib.sha256(json.dumps(entry,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            jobs.append(entry)
        groups.append({"category":category,"category_short":typ.get("shortName"),"jobs":jobs})
    return groups

def query_state(browser, state, url=URL):
    page=browser.new_page(viewport={"width":1440,"height":1000},locale="de-AT")
    responses=[]
    page.on("response",lambda r:responses.append(r) if r.request.resource_type in ("xhr","fetch") else None)
    out={"state":state,"checked_at":now(),"status":"error","all_count":None,"ahs_bmhs_count":None,"jobs":[]}
    try:
        response=page.goto(url,wait_until="domcontentloaded",timeout=45000)
        if response and response.status>=400:
            raise RuntimeError(f"HTTP {response.status}")
        c,p,available=options(page,"filterTenantId")
        out["available_states"]=available
        if state not in available:
            out.update(status="state_not_offered",message="Bundesland im aktiven Portalfilter nicht angeboten; keine Aussage über Null Treffer.")
            return out
        choose(c,p,state)
        start=len(responses)
        total=search(page)
        out["all_count"]=total
        groups=decode_groups(get_search_payload(responses,start,total))
        out["all_job_count"]=sum(len(g["jobs"]) for g in groups)
        out["broad_categories"]=sorted(set(g["category"] for g in groups))
        out["category_counts"]={k:sum(len(g["jobs"]) for g in groups if g["category"]==k) for k in out["broad_categories"]}
        target=[g for g in groups if is_teaching_target(g["category"]) or is_teaching_target(g["category_short"] or "")]
        unknown=[g["category"] for g in groups if g not in target and not (known_other_category(g["category"]) or known_other_category(g["category_short"] or ""))]
        if unknown:
            raise RuntimeError(f"Nicht eingeordnete Ausschreibungsarten: {sorted(set(unknown))}")
        out["jobs"]=[j for g in target for j in g["jobs"]]
        out["ahs_bmhs_count"]=len(out["jobs"])
        out["ahs_bmhs_search_hits"]=len(target)
        out["status"]="verified"
        out["method"]="Interaktive Suche, vollständige öffentliche JSON-Antwort mit UI-Trefferzahl abgeglichen"
        # When available, verify the category filter independently, too.
        if target:
            c,p,categories=options(page,"announcementType")
            out["categories"]=categories
            matching=[v for v in categories if is_teaching_target(v)]
            if len(matching)==1:
                choose(c,p,matching[0])
                start=len(responses)
                narrow_count=search(page)
                narrow=decode_groups(get_search_payload(responses,start,narrow_count))
                narrow_jobs=[j for g in narrow for j in g["jobs"]]
                if {j["source_job_id"] for j in narrow_jobs}!={j["source_job_id"] for j in out["jobs"]}:
                    raise RuntimeError("Abweichung zwischen breiter und gefilterter Suche")
                out["filtered_count_verified"]=True
            else:
                close_options(c)
                out["filtered_count_verified"]=False
        return out
    except Exception as exc:
        out.update(status="error",message=f"{type(exc).__name__}: {str(exc)[:350]}",jobs=[],ahs_bmhs_count=None)
        return out
    finally:
        page.close()

def build_report(regions, old):
    changes = []
    baseline = dict(old.get("last_verified",{}))
    for r in regions:
        if r["status"]!="verified":
            continue # failure never replaces last known-good state
        before = baseline.get(r["state"],[])
        oldids={j["id"] for j in before}
        newids={j["id"] for j in r["jobs"]}
        for j in r["jobs"]:
            if j["id"] not in oldids:
                changes.append({"state":r["state"],"type":"new_or_changed","job":j})
        if r["state"] in baseline:
            for j in before:
                if j["id"] not in newids:
                    changes.append({"state":r["state"],"type":"no_longer_listed","job":j})
        baseline[r["state"]]=r["jobs"]
    checked=now()
    cutoff=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(days=14)).isoformat()
    recent=[e for e in old.get("recent_changes",[]) if e.get("checked_at","")>=cutoff]
    recent.extend(dict(change,checked_at=checked) for change in changes)
    return {"schema":1,"checked_at":checked,"source":URL,"github_run_id":os.getenv("GITHUB_RUN_ID"),"github_event":os.getenv("GITHUB_EVENT_NAME"),"regions":regions,"changes":changes,
            "recent_changes":recent,"last_verified":baseline,"complete":all(r["status"]=="verified" for r in regions)}

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--url",default=URL)
    parser.add_argument("--results",type=Path,default=RESULTS)
    args=parser.parse_args()
    prior=load_json(args.results/"latest.json",{})
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(**browser_options())
            try:
                regions=[query_state(browser,s,args.url) for s in STATES]
            finally:
                browser.close()
    except Exception as exc:
        regions=[{"state":s,"status":"error","all_count":None,"ahs_bmhs_count":None,
                  "jobs":[],"message":f"Browserfehler: {type(exc).__name__}: {str(exc)[:350]}"} for s in STATES]
    report=build_report(regions,prior)
    write_json(args.results/"latest.json",report)
    for r in report["regions"]:
        print(f'{r["state"]}: {r["status"]} | alle={r["all_count"]} | AHS/BMHS={r["ahs_bmhs_count"]}')
    # Preserve new status even on partial/failing run. Nonzero signals error; no retries through access barriers.
    return 0 if all(r["status"]!="error" for r in regions) else 2

if __name__=="__main__":
    sys.exit(main())
