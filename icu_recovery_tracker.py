#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
icu_recovery_tracker.py -- runs after icu_billing_tracker.py.

For every patient in icu_recovery_cases_v (outdated ICU balance, or has a recovery allocation):
  1. reads the COMPLETE decree list from the new AND the old SMC account (all sources, stopped or not)
  2. reads each decree's description and ALL its receipts
  3. stores them (icu_patient_decrees / icu_decree_receipts) and rebuilds the receipt attribution in SQL

UNREACHABLE decrees: SMC marks a decree whose validity period passed with an ORANGE decree number (no link, its page
answers HTTP 500). Such a decree is stored with unreachable = true (+ reason / since), its page and receipts are never
requested, its stored receipts are left untouched and its balance is excluded everywhere downstream. If one account flags
it but the other still lists it as a link, it is reachable (through that account). Reachable-but-expired decrees (link
present) are ordinary decrees - their balance is read as usual.

READ-ONLY on SMC: only DecreesSearch, the decree page GET and GetHospitalDecreeReceipts.
UpdateStatusToProcessing (fired by the portal's page script) is never called.

A missing result table is a FAILED read, never an empty history: the portal renders the table even when
it has no rows. A failed portal never deletes or blanks stored data.

Secrets: SMC_USERNAME / SMC_PASSWORD (new account, existing), SMC_USERNAME_OLD / SMC_PASSWORD_OLD (old account).
"""
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import smc_session as smc
import icu_billing_tracker as icu

log = logging.getLogger("icu_recovery")
CAIRO = ZoneInfo("Africa/Cairo")
SEARCH_FROM = os.environ.get("RECOVERY_SEARCH_FROM", "2018-01-01")
MAX_PAGES = 60
DELAY = 0.3
FORM = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}


class Incomplete(Exception):
    """A portal read that cannot be trusted as complete."""


def _txt(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el is not None else ""


# ---------------------------------------------------------------- parsing (tested against the HAR)
def parse_decree_list(html: str) -> List[dict]:
    table = BeautifulSoup(html or "", "html.parser").find("table", {"id": "requestTable"})
    if table is None:
        raise Incomplete("decree list page has no requestTable")
    out = []
    for tr in table.find_all("tr")[1:]:
        td = tr.find_all("td")
        if len(td) < 10:
            continue
        num = icu.digits(_txt(td[0]))
        if not num:
            continue
        try:
            state = icu.decree_cell_state(td[0])          # link = reachable, orange span = unreachable, else: error
        except icu.UnrecognisedDecreeCell as e:
            raise Incomplete(f"decree {num}: {e}")
        out.append({"decree_number": num, "unreachable": state["unreachable"], "unreachable_reason": state["reason"],
                    "patient_nid": icu.digits(_txt(td[2])),
                    "decree_date": icu.to_date(icu.ar2en(_txt(td[3]))), "decree_type": _txt(td[4]),
                    "decree_value": icu.to_float(_txt(td[5])),      # column 6 = original value
                    "value_left": icu.to_float(_txt(td[7])),        # column 8 = remaining
                    "expired_text": _txt(td[8]), "status_text": _txt(td[9])})
    return out


def parse_decree_text(html: str) -> dict:
    table = BeautifulSoup(html or "", "html.parser").find("table", {"id": "decreeTable"})
    if table is None:
        raise Incomplete("decree page has no decreeTable")
    t = icu.ar2en(_txt(table))

    def grab(label, stop):
        m = re.search(label + r":\s*(.*?)\s*(?=" + stop + r"|$)", t)
        return (m.group(1).strip() or None) if m else None

    died = re.search(r"بتاريخ وفاة\s*:\s*(\d{1,2})/(\d{1,2})/(\d{4})", t)
    return {"duration_text": grab("المدة", "التشخيص:"), "diagnosis": grab("التشخيص", "الإجراء:"),
            "description": grab("الإجراء", "هذه الحالة"),
            "deceased_on": date(int(died[3]), int(died[2]), int(died[1])).isoformat() if died else None}


class Receipts(list):
    """Receipts of one decree; `skipped` describes the rows that could not be read (shape only, no patient data)."""
    def __init__(self):
        super().__init__()
        self.skipped: List[str] = []


def parse_receipts(html: str, decree_number: str) -> Receipts:
    soup = BeautifulSoup(html or "", "html.parser")
    table = soup.find("table", {"id": "hospDecreeReceiptTblId"})
    if table is None:
        raise Incomplete("receipt response has no receipt table")
    out = Receipts()
    for tr in table.find_all("tr", class_="item"):
        td = tr.find_all("td")
        if len(td) < 8:
            raise Incomplete("receipt row layout changed")
        rid, value = icu.digits(_txt(td[0])), icu.to_float(_txt(td[6]))
        st = tr.find("input", class_="STATUSID")
        code = (st.get("value") if st else "") or ""
        if not rid or value is None:      # one odd row must not leave the whole patient uninvestigated
            out.skipped.append(f"code={'yes' if rid else 'EMPTY'} value={'yes' if value is not None else 'EMPTY'} status={code or '-'}")
            continue
        try:
            when = datetime.strptime(icu.ar2en(_txt(td[2])), "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=CAIRO)
        except ValueError:
            out.skipped.append(f"date unreadable status={code or '-'}")
            continue
        out.append({"receipt_id": rid, "decree_number": decree_number, "title": _txt(td[1]),
                    "registered_at": when.astimezone(timezone.utc).isoformat(), "value": value,
                    "status_code": code, "status_text": _txt(td[3]),
                    "notes": _txt(td[4]) or None, "claim_no": icu.digits(_txt(td[7])) or None})
    return out


def reconcile_diff(value, left, receipts) -> Optional[float]:
    """(original - receipts) - portal balance. 0 = reconciles. Source values are never altered.
    Seen on SMC: a rejected-and-returned receipt (R00) STILL holds the decree balance, so a gap that equals
    exactly the rejected receipts also reconciles (they are still never counted as recovered)."""
    if value is None or left is None:
        return None
    rej = sum(r["value"] for r in receipts if r["status_code"].upper().startswith("R"))
    diff = round(value - sum(r["value"] for r in receipts) + rej - left, 2)
    return 0.0 if abs(diff - rej) < 0.01 else diff


def merge_portals(per_portal: Dict[str, List[dict]], key: str, compare=()) -> Dict[str, dict]:
    """One row per decree / receipt whatever the number of accounts that list it."""
    out: Dict[str, dict] = {}
    for portal, rows in per_portal.items():
        for r in rows:
            k = r[key]
            if k not in out:
                out[k] = dict(r, portals=[portal])
                continue
            have = out[k]
            if portal not in have["portals"]:
                have["portals"].append(portal)
            diff = [c for c in compare if have.get(c) != r.get(c)]
            if diff:
                have["portal_conflict"] = f"{portal} differs on {', '.join(diff)}"
    return out


# ---------------------------------------------------------------- portal I/O
class Portal:
    def __init__(self, name: str, user: str, password: str):
        self.name, self.ok = name, False
        self.sess = smc.SMCSession(username=user, password=password)     # own cookie jar per account
        self.sess._portal = name
        self.login()

    def login(self) -> bool:
        """Many runners log in to the same account at once, so a refused login is retried."""
        if not (self.sess.username and self.sess.password):
            return False
        for attempt in range(3):
            self.ok = self.sess.login()
            if self.ok:
                break
            time.sleep(10 * (attempt + 1))
        return self.ok

    def call(self, method: str, path: str, **kw) -> str:
        for attempt in (1, 2):
            resp = icu.smc_request(self.sess, method, f"{smc.BASE_URL}{path}", **kw)
            if resp is None:
                raise Incomplete("portal unavailable")
            if not icu.looks_like_login(resp.text):
                time.sleep(DELAY)
                return resp.text
            if attempt == 1 and not self.sess.login():
                break
        raise Incomplete("session expired and re-login failed")

    def decrees(self, nid: str) -> List[dict]:
        found: Dict[str, dict] = {}
        # search flags are "show only" filters in the portal UI: every combination is queried and unioned
        for source in ("1", "2"):
            for stopped in ("N", "Y"):
                for retrieved in ("N", "Y"):
                    seen = set()
                    for page in range(1, MAX_PAGES + 1):
                        rows = parse_decree_list(self.call("POST", "/smc/Decrees/DecreesSearch", headers=FORM, data={
                            "decreeID": "", "NationalID": nid, "PatientName": "", "dateFrom": SEARCH_FROM,
                            "dateTo": icu.today_cairo().isoformat(), "Retrieved": retrieved, "decreeStatus": "",
                            "decreeSource": source, "stoppedDecree": stopped, "page": str(page)}))
                        fresh = [r for r in rows if r["decree_number"] not in seen]
                        if not fresh:
                            break
                        for r in fresh:
                            if r["patient_nid"] != nid:
                                raise Incomplete("search returned another patient's decree")
                            seen.add(r["decree_number"])
                            found.setdefault(r["decree_number"], dict(r, decree_source=source))
                    else:
                        raise Incomplete("page limit reached")
        return list(found.values())

    def text(self, num: str) -> dict:
        return parse_decree_text(self.call("GET", f"/smc/DecreeTreatmentProcedure/Create/{num}"))

    def receipts(self, num: str) -> List[dict]:
        return parse_receipts(self.call("POST", "/smc//HospDecreeReceipts/GetHospitalDecreeReceipts",
                                        data={"decreeId": num}, headers=FORM), num)


# ---------------------------------------------------------------- one patient
def scan_patient(nid: str, portals: List[Portal], stored: Dict[str, dict]):
    """-> (decree rows, receipt rows, per-portal ok, decree numbers whose receipts are complete, errors)"""
    lists, errors, ok = {}, [], {p.name: False for p in portals}
    for p in portals:
        if not p.ok:
            errors.append(f"{p.name}: login failed or credentials missing")
            continue
        try:
            lists[p.name] = p.decrees(nid)
            ok[p.name] = True
        except Incomplete as e:
            errors.append(f"{p.name}: {e}")
    decrees = merge_portals(lists, "decree_number", ("decree_value", "value_left"))
    # reachability: an account whose search shows the number as a LINK can still open the decree, so the decree is
    # unreachable only when every account that lists it flags it (orange, no link)
    dead_in = {num: {n for n, rows in lists.items() for r in rows if r["decree_number"] == num and r.get("unreachable")}
               for num in decrees}
    receipts, complete = {}, set()
    by_name = {p.name: p for p in portals}
    for num, d in decrees.items():
        d["unreachable"] = set(d["portals"]) <= dead_in[num]
        d["unreachable_reason"] = (icu.UNREACHABLE_REASON if d["unreachable"] else None)
        if d["unreachable"]:
            d["receipts_total"] = d["reconcile_diff"] = None     # nothing can be read, nothing to reconcile
            continue                                              # not in `complete`: stored receipts stay as they were
        per, good, skipped = {}, True, []
        for name in (n for n in d["portals"] if n not in dead_in[num]):
            p = by_name[name]
            try:
                per[name] = p.receipts(num)
                skipped += [f"{name}: {x}" for x in getattr(per[name], "skipped", [])]
            except Incomplete as e:
                good, ok[name] = False, False
                errors.append(f"{name}: decree {num}: {e}")
                continue
            if (stored.get(num) or {}).get("description") or d.get("description"):
                continue
            try:
                d.update(p.text(num))
            except Incomplete as e:      # description only: it must not leave the whole patient "not investigated"
                log.warning(f"{name}: decree {num}: description not read: {e}")
        merged = merge_portals(per, "receipt_id", ("value", "status_code"))
        receipts.update(merged)
        # balance only comparable / removals only trustworthy when every account that knows the decree answered
        if good and len(d["portals"]) >= len((stored.get(num) or {}).get("portals") or []):
            complete.add(num)
            d["receipts_total"] = round(sum(r["value"] for r in merged.values()
                                            if not r["status_code"].upper().startswith("R")), 2)
            d["reconcile_diff"] = reconcile_diff(d["decree_value"], d["value_left"], list(merged.values()))
            if skipped:
                log.warning(f"decree {num}: unreadable receipt row(s): {'; '.join(skipped)}")
                # the readable receipts explain the whole balance -> the odd row holds no money. Otherwise flag the decree
                # and do not treat its receipt list as complete (stored receipts are never marked removed).
                if d["reconcile_diff"] != 0:
                    complete.discard(num)
                    d["portal_conflict"] = "صف فاتورة غير مقروء على الموقع - راجع القرار يدوياً"
    return decrees, receipts, ok, complete, errors


def persist(sb, nid: str, decrees, receipts, ok, complete, errors, stored):
    now = icu.now_iso()
    rows = []
    for num, d in decrees.items():
        row = dict(d, patient_nid=nid, checked_at=now, decree_date=icu.iso(d.get("decree_date")),
                   portals=sorted(set(d["portals"]) | set((stored.get(num) or {}).get("portals") or [])),
                   portal_conflict=d.get("portal_conflict"), unreachable=bool(d.get("unreachable")),
                   unreachable_reason=d.get("unreachable_reason"), unreachable_checked_at=now,
                   unreachable_since=((stored.get(num) or {}).get("unreachable_since") or now) if d.get("unreachable") else None)
        if d.get("unreachable"):
            row["reconcile_diff"] = None
        if num in complete:
            row["receipts_checked_at"] = now
        rows.append(row)
    icu.upsert_uniform("icu_patient_decrees", rows, "decree_number")
    icu.upsert_uniform("icu_decree_receipts",
                       [dict({k: v for k, v in r.items() if k != "portal_conflict"}, patient_nid=nid,
                             active=True, removed_at=None, last_seen_at=now) for r in receipts.values()],
                       "receipt_id")
    for num in complete:       # receipts that disappeared from a fully-read decree (deleted / replaced on SMC)
        keep = [r for r, v in receipts.items() if v["decree_number"] == num]
        flt = f"decree_number=eq.{num}&active=eq.true" + (f"&receipt_id=not.in.({','.join(keep)})" if keep else "")
        sb.patch("icu_decree_receipts", flt, {"active": False, "removed_at": now})
    scan = {"patient_nid": nid, "last_attempt_at": now, "new_ok": ok.get("new", False), "old_ok": ok.get("old", False),
            "note": "; ".join(errors)[:900] or None}
    if ok.get("new") and ok.get("old"):
        scan["last_complete_at"] = now
    icu.upsert_uniform("icu_recovery_scans", [scan], "patient_nid")
    resp = requests.post(f"{sb.SUPABASE_URL}/rest/v1/rpc/icu_recovery_reconcile", headers=sb._headers(),
                         json={"p_nid": nid}, timeout=60)
    if resp.status_code not in (200, 204):
        raise RuntimeError(f"reconcile failed ({resp.status_code}): {resp.text[:300]}")


def main() -> int:
    import supabase_client as sb
    nids = sorted({r["patient_nid"] for r in sb.fetch_all("icu_recovery_cases_v", "patient_nid", "order=admission_id")})
    if not nids:
        log.info("no recovery cases - nothing to read")
        return 0
    # same split as the stay tracker: sorted national ids dealt round-robin, every runner computes the same map,
    # so each patient is read by exactly one runner (and reconciled under that runner's per-patient lock)
    total, index = icu.SHARD_TOTAL, icu.SHARD_INDEX
    if total > 1:
        all_n = len(nids)
        nids = [n for n, k in icu.shard_map(nids, total).items() if k == index]
        nids.sort()
        log.info(f"shard {index + 1}/{total}: {len(nids)} of {all_n} patient(s) belong to this runner")
        if not nids:
            return 0
    portals = [Portal("new", smc.USERNAME, smc.PASSWORD),
               Portal("old", os.environ.get("SMC_USERNAME_OLD", ""), os.environ.get("SMC_PASSWORD_OLD", ""))]
    for p in portals:
        log.info(f"{p.name} account login: {'OK' if p.ok else 'FAILED'}")
    def read(nid: str, label: str):
        """-> (errors, crashed)"""
        try:
            stored = {r["decree_number"]: r for r in sb.fetch_all(
                "icu_patient_decrees", "decree_number,description,portals,unreachable_since",
                f"patient_nid=eq.{nid}&order=decree_number")}
            decrees, receipts, ok, complete, errors = scan_patient(nid, portals, stored)
            persist(sb, nid, decrees, receipts, ok, complete, errors, stored)
            log.info(f"{label} {icu._mask(nid)}: {len(decrees)} decree(s), {len(receipts)} receipt(s)"
                     + (f" | INCOMPLETE: {'; '.join(errors)}" if errors else ""))
            return errors, False
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e).replace(nid, icu._mask(nid))[:300]}"
            log.error(f"{label} {icu._mask(nid)}: {msg}")
            return [msg], True

    results = {nid: read(nid, f"{i}/{len(nids)}") for i, nid in enumerate(nids, 1)}   # saved one by one
    retry = [n for n, (errors, _) in results.items() if errors]
    if retry:                      # one more pass: most failures are a busy portal or a refused login
        log.info(f"retrying {len(retry)} incomplete patient(s)")
        time.sleep(30)
        for p in portals:
            if not p.ok:
                p.login()
        results.update({n: read(n, "retry") for n in retry})

    bad = {n: r for n, r in results.items() if r[0]}
    reasons: Dict[str, int] = {}
    for errors, _ in bad.values():
        for e in errors:
            key = re.sub(r"\d{4,}", "#", e)[:160]          # no decree / national ids in the run summary
            reasons[key] = reasons.get(key, 0) + 1
    for reason, count in sorted(reasons.items(), key=lambda kv: -kv[1])[:8]:
        print(f"::warning title=ICU recovery incomplete::{count}x {reason}", flush=True)
    log.info(f"done{f' (shard {index + 1}/{total})' if total > 1 else ''}: {len(nids)} patient(s), {len(bad)} incomplete")
    # red only when the runner could do nothing at all; incomplete patients are flagged in the app and re-read next run
    nothing = not any(p.ok for p in portals) or all(crashed for _, crashed in results.values())
    return 1 if nothing else 0


if __name__ == "__main__":
    sys.exit(main())
