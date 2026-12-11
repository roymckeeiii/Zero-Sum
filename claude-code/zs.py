#!/usr/bin/env python3
"""Zero Sum for Claude Code: the deterministic half of a cleanup, with no server.

Claude reads Gmail through the Gmail connector and does the AI part (planning a sender, judging AI-sort mail) itself.
This script does everything that must not depend on the model's mood: it checks plans, decides what each thread gets,
refuses threads it cannot act on safely, turns decisions into exact Gmail connector calls, and keeps the undo list.

State is one JSON file (see STATE below). It holds sender addresses, so it is kept out of this public repository: the
skill stores it in the user's Google Drive and passes a local copy here with --state.

Commands (all read and write JSON; `-` means stdin/stdout):
  zs.py new-state                               print an empty state
  zs.py clean-plan PLAN.json                    validate one plan the way the hosted AI planner does
  zs.py set-plan --state S --sender A PLAN.json store a cleaned plan for sender A (status "new")
  zs.py protect --state S ADDR_OR_@DOMAIN...    protect senders / domains (never cleared)
  zs.py unprotect --state S ADDR_OR_@DOMAIN...
  zs.py senders THREADS.json...                 sender counts from search_threads results, biggest first
  zs.py decide --state S [--sender A] [--verdicts V.json] [--all-statuses] THREADS.json...
                                                what each thread gets, with the Gmail calls to make
  zs.py act --state S --action ACTION [--sender A] THREADS.json...
                                                one action for every thread given, no plan needed (quarantine
                                                clear/release, "archive everything from X"); protect still wins
  zs.py record --state S DECISION.json          after the calls ran: mark plans applied, push an undo batch
  zs.py sweep-queries --state S [--since YYYY/MM/DD]
                                                Gmail queries that find new mail from applied plans
  zs.py undo --state S                          pop the last batch and print the calls that reverse it
"""
import argparse
import datetime
import json
import re
import sys

ACTIONS = ("keep", "star", "archive", "quarantine", "delete")
GROUP_ACTIONS = ACTIONS
QUARANTINE = "Zero Sum/Quarantine"
UNDO_KEEP = 50
SWEEP_SENDERS_PER_QUERY = 15

STATE = {"version": 1, "protected": [], "plans": {}, "labels": {}, "last_sweep": None, "undo": []}


# ------------------------------------------------------------------------------------------------ small helpers
def load(path):
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(path, data):
    text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    if path == "-":
        sys.stdout.write(text)
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def out(data):
    save("-", data)


def addr(sender):
    """'Name <a@b.com>' or 'a@b.com' -> 'a@b.com' (lower case); '' when there is no address."""
    s = str(sender or "")
    m = re.search(r"<([^<>@\s]+@[^<>\s]+)>", s) or re.search(r"([^\s<>\"']+@[^\s<>\"']+)", s)
    return m.group(1).strip().lower().rstrip(".") if m else ""


def norm_protect(p):
    p = str(p or "").strip().lower()
    if p.startswith("@"):
        return p if re.fullmatch(r"@[a-z0-9.-]+\.[a-z]{2,}", p) else ""
    return addr(p)


def is_protected(state, a):
    a = a.lower()
    dom = a.rsplit("@", 1)[-1]
    for p in state.get("protected", []):
        if p.startswith("@"):
            d = p[1:]
            if dom == d or dom.endswith("." + d):
                return True
        elif p == a:
            return True
    return False


def clean_words(ws):
    words = [re.sub(r"[^\w\s'&$%!-]", " ", str(w), flags=re.U).strip()[:40] for w in (ws or [])][:6]
    return [re.sub(r"\s+", " ", w) for w in words if w.strip()]


def clean_plan(p):
    """Same limits as the hosted planner (ai.make_plan): at most 4 groups of 1-6 words, known actions only, and an AI
    rule only when one is written. Anything unknown falls back to quarantine, the reversible choice."""
    if not isinstance(p, dict):
        raise ValueError("a plan is a JSON object")
    groups = []
    for g in (p.get("groups") or [])[:4]:
        if not isinstance(g, dict):
            continue
        words = clean_words(g.get("words"))
        if words and g.get("action") in GROUP_ACTIONS:
            groups.append({"label": re.sub(r"\s+", " ", str(g.get("label") or ""))[:40], "words": words,
                           "action": g["action"]})
    default = p.get("default") if p.get("default") in GROUP_ACTIONS else "quarantine"
    rule = re.sub(r"\s+", " ", str(p.get("keep_rule") or ""))[:400].strip()
    mode = "ai" if p.get("mode") == "ai" and rule else "words"
    return {"mode": mode, "groups": groups if mode == "words" else [], "default": default, "keep_rule": rule,
            "reason": re.sub(r"\s+", " ", str(p.get("reason") or ""))[:300]}


def word_hit(word, subject):
    """A word or phrase matches whole words, case-insensitively: 'order' matches 'Your order shipped', not 'border'."""
    w = re.escape(word.lower()).replace(r"\ ", r"\s+")
    return re.search(r"(?<!\w)" + w + r"(?!\w)", subject.lower()) is not None


# ------------------------------------------------------------------------------------------------ thread parsing
def load_threads(args):
    """Files of search_threads results. The connector's search results carry no labels, so a file may be named as
    inbox=PATH (searched with in:inbox) or archived=PATH (searched with -in:inbox): that is how a thread's place is
    known, and so how an undo puts it back exactly."""
    out = []
    for arg in args:
        where, _, path = arg.partition("=") if arg.split("=", 1)[0] in ("inbox", "archived") else ("", "", arg)
        out.append((where, load(path)))
    return threads_of(out)


def threads_of(blobs):
    """(where, search_threads result) pairs (one or many pages, or bare lists) -> unique threads, first seen wins."""
    seen, res = set(), []
    for where, b in blobs:
        items = b.get("threads", []) if isinstance(b, dict) else (b if isinstance(b, list) else [])
        for t in items:
            if isinstance(t, dict) and t.get("id") and t["id"] not in seen:
                seen.add(t["id"])
                res.append(dict(t, _where=where) if where else t)
    return res


def view(t):
    """One thread -> (sender, subject, snippet, labels, problem). A thread is only acted on when every message in it is
    visible and from the same sender: a reply from you or someone else in it must never be archived or trashed."""
    msgs = [m for m in (t.get("messages") or []) if isinstance(m, dict)]
    if not msgs:
        return "", "", "", [], "no messages in the search result"
    senders = {addr(m.get("sender")) for m in msgs}
    count = t.get("messageCount", len(msgs))
    newest = msgs[-1]
    labels = sorted({lab for m in msgs for lab in (m.get("labelIds") or [])})
    if not labels and t.get("_where"):
        labels = ["INBOX"] if t["_where"] == "inbox" else ["ARCHIVED"]
    subject = str(msgs[0].get("subject") or newest.get("subject") or "")
    snippet = str(newest.get("snippet") or t.get("snippet") or "")
    if len(senders) != 1 or "" in senders:
        return "", subject, snippet, labels, "thread has more than one sender"
    if isinstance(count, int) and count > len(msgs):
        return senders.pop(), subject, snippet, labels, "thread has more messages than the search shows"
    return senders.pop(), subject, snippet, labels, None


def calls_for(action, thread, qlabel):
    if action == "star":
        return [{"tool": "label_thread", "threadId": thread, "labelIds": ["STARRED"]}]
    if action == "archive":
        return [{"tool": "unlabel_thread", "threadId": thread, "labelIds": ["INBOX"]}]
    if action == "quarantine":
        if not qlabel:
            raise SystemExit(f"no quarantine label id in state: create the Gmail label '{QUARANTINE}' and store its "
                             "id under labels.quarantine")
        return [{"tool": "label_thread", "threadId": thread, "labelIds": [qlabel]},
                {"tool": "unlabel_thread", "threadId": thread, "labelIds": ["INBOX"]}]
    if action == "delete":
        return [{"tool": "trash_thread", "threadId": thread}]
    if action == "release":
        return [{"tool": "unlabel_thread", "threadId": thread, "labelIds": [qlabel]},
                {"tool": "label_thread", "threadId": thread, "labelIds": ["INBOX"]}]
    return []


def undo_calls(item, qlabel):
    """The calls that put one thread back as it was before `action`, using the labels it had then."""
    t, action, had = item["thread"], item["action"], set(item.get("labels") or [])
    if action == "star":
        return [] if "STARRED" in had else [{"tool": "unlabel_thread", "threadId": t, "labelIds": ["STARRED"]}]
    back = [{"tool": "label_thread", "threadId": t, "labelIds": ["INBOX"]}] if "INBOX" in had else []
    if action == "archive":
        return back
    if action == "quarantine":
        return [{"tool": "unlabel_thread", "threadId": t, "labelIds": [qlabel]}] + back
    if action == "delete":
        return [{"tool": "unlabel_thread", "threadId": t, "labelIds": ["TRASH"]}] + back
    if action == "release":
        return [{"tool": "label_thread", "threadId": t, "labelIds": [qlabel]},
                {"tool": "unlabel_thread", "threadId": t, "labelIds": ["INBOX"]}]
    return []


# ------------------------------------------------------------------------------------------------ commands
def cmd_decide(a):
    state = load(a.state)
    plans = state.get("plans", {})
    only = addr(a.sender) if a.sender else None
    verdicts = load(a.verdicts) if a.verdicts else {}
    keep_ids = {str(x) for x in (verdicts.get("keep") or [])}
    drop_ids = {str(x) for x in (verdicts.get("drop") or [])}
    if keep_ids & drop_ids:
        raise SystemExit("a thread is in both keep and drop; nothing was decided")
    qlabel = state.get("labels", {}).get("quarantine")
    res = {"actions": [], "skipped": [], "needs_verdict": [], "unplanned": {}}
    for t in load_threads(a.threads):
        tid = t["id"]
        sender, subject, snippet, labels, problem = view(t)
        everyone = {addr(m.get("sender")) for m in t.get("messages") or [] if isinstance(m, dict)}
        if only and only not in everyone:
            continue
        if problem:
            res["skipped"].append({"thread": tid, "sender": sender or only or ", ".join(sorted(everyone)),
                                   "subject": subject, "reason": problem})
            continue
        if is_protected(state, sender):
            res["skipped"].append({"thread": tid, "sender": sender, "subject": subject, "reason": "protected"})
            continue
        if "TRASH" in labels or "SPAM" in labels:
            continue
        plan = plans.get(sender)
        if not plan or plan.get("status") == "skipped" or (plan.get("status") != "applied" and not a.all_statuses
                                                          and sender != only):
            res["unplanned"][sender] = res["unplanned"].get(sender, 0) + 1
            continue
        if plan.get("mode") == "ai":
            if tid in keep_ids:
                action, group = "keep", "AI: keep"
            elif tid in drop_ids:
                action, group = plan.get("default", "quarantine"), "AI: not kept"
            else:
                res["needs_verdict"].append({"thread": tid, "sender": sender, "subject": subject[:150],
                                             "snippet": snippet[:200], "rule": plan.get("keep_rule", "")})
                continue
        else:
            action, group = plan.get("default", "quarantine"), "everything else"
            for g in plan.get("groups", []):
                if any(word_hit(w, subject) for w in g.get("words", [])):
                    action, group = g["action"], g.get("label") or "group"
                    break
        if action in ("archive", "quarantine", "delete") and not labels:
            res["skipped"].append({"thread": tid, "sender": sender, "subject": subject, "reason":
                                   "not known whether it is in the inbox: search with in:inbox and -in:inbox "
                                   "and pass the files as inbox=PATH and archived=PATH"})
            continue
        if action == "archive" and "INBOX" not in labels:
            action = "keep"
        calls = calls_for(action, tid, qlabel)
        res["actions"].append({"thread": tid, "sender": sender, "subject": subject[:150], "group": group,
                               "action": action, "labels": labels, "calls": calls})
    res["summary"] = {}
    for x in res["actions"]:
        key = f"{x['sender']} -> {x['action']}"
        res["summary"][key] = res["summary"].get(key, 0) + 1
    out(res)


def cmd_act(a):
    """A fixed action for every thread given. Planless, so it never marks a plan applied; record still makes it
    undoable."""
    state = load(a.state)
    only = addr(a.sender) if a.sender else None
    qlabel = state.get("labels", {}).get("quarantine")
    res = {"actions": [], "skipped": []}
    for t in load_threads(a.threads):
        tid = t["id"]
        sender, subject, _, labels, problem = view(t)
        everyone = {addr(m.get("sender")) for m in t.get("messages") or [] if isinstance(m, dict)}
        if only and only not in everyone:
            continue
        reason = problem or ("protected" if is_protected(state, sender) else None)
        if not reason and not labels and a.action != "star":
            reason = "not known whether it is in the inbox: pass the file as inbox=PATH or archived=PATH"
        if reason:
            res["skipped"].append({"thread": tid, "sender": sender or ", ".join(sorted(everyone)), "subject": subject,
                                   "reason": reason})
            continue
        action = "keep" if a.action == "archive" and "INBOX" not in labels else a.action
        if a.action == "release":
            labels = sorted(set(labels) | {qlabel})
        res["actions"].append({"thread": tid, "sender": sender, "subject": subject[:150], "group": "manual",
                               "action": action, "labels": labels, "planless": True,
                               "calls": calls_for(action, tid, qlabel)})
    res["summary"] = {}
    for x in res["actions"]:
        key = f"{x['sender']} -> {x['action']}"
        res["summary"][key] = res["summary"].get(key, 0) + 1
    out(res)


def cmd_record(a):
    state = load(a.state)
    dec = load(a.decision)
    done = [x for x in dec.get("actions", []) if x.get("calls") and not x.get("failed")]
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if done:
        state.setdefault("undo", []).append({"at": now, "items": [
            {"thread": x["thread"], "sender": x["sender"], "action": x["action"], "labels": x.get("labels", [])}
            for x in done]})
        state["undo"] = state["undo"][-UNDO_KEEP:]
    for s in {x["sender"] for x in dec.get("actions", []) if not x.get("planless")}:
        p = state.get("plans", {}).get(s)
        if p and p.get("status") != "applied":
            p["status"], p["applied_at"] = "applied", now
    if a.swept:
        state["last_sweep"] = a.swept
    save(a.state, state)
    out({"recorded": len(done), "undo_batches": len(state.get("undo", []))})


def cmd_undo(a):
    state = load(a.state)
    if not state.get("undo"):
        raise SystemExit("nothing to undo")
    batch = state["undo"].pop()
    q = state.get("labels", {}).get("quarantine")
    calls = [c for item in batch["items"] for c in undo_calls(item, q)]
    save(a.state, state)
    out({"batch_at": batch["at"], "threads": len(batch["items"]), "calls": calls})


def cmd_sweep(a):
    state = load(a.state)
    since = a.since or state.get("last_sweep")
    if not since:
        since = (datetime.date.today() - datetime.timedelta(days=2)).strftime("%Y/%m/%d")
    senders = sorted(s for s, p in state.get("plans", {}).items() if p.get("status") == "applied")
    qs = []
    for i in range(0, len(senders), SWEEP_SENDERS_PER_QUERY):
        chunk = senders[i:i + SWEEP_SENDERS_PER_QUERY]
        qs.append(f"from:({' OR '.join(chunk)}) after:{since}")
    out({"since": since, "today": datetime.date.today().strftime("%Y/%m/%d"), "queries": qs})


def cmd_senders(a):
    counts = {}
    for t in load_threads(a.threads):
        for m in t.get("messages") or []:
            s = addr(m.get("sender"))
            if s:
                c = counts.setdefault(s, {"sender": s, "messages": 0, "subjects": []})
                c["messages"] += 1
                sub = str(m.get("subject") or "")[:120]
                if sub and sub not in c["subjects"] and len(c["subjects"]) < 80:
                    c["subjects"].append(sub)
    out(sorted(counts.values(), key=lambda c: -c["messages"]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("new-state")
    p = sub.add_parser("clean-plan"); p.add_argument("plan")
    p = sub.add_parser("set-plan"); p.add_argument("--state", required=True); p.add_argument("--sender", required=True)
    p.add_argument("plan")
    for name in ("protect", "unprotect"):
        p = sub.add_parser(name); p.add_argument("--state", required=True); p.add_argument("who", nargs="+")
    p = sub.add_parser("senders"); p.add_argument("threads", nargs="+")
    p = sub.add_parser("decide"); p.add_argument("--state", required=True); p.add_argument("--sender")
    p.add_argument("--verdicts"); p.add_argument("--all-statuses", action="store_true"); p.add_argument("threads", nargs="+")
    p = sub.add_parser("act"); p.add_argument("--state", required=True); p.add_argument("--sender")
    p.add_argument("--action", required=True, choices=ACTIONS + ("release",)); p.add_argument("threads", nargs="+")
    p = sub.add_parser("record"); p.add_argument("--state", required=True); p.add_argument("--swept")
    p.add_argument("decision")
    p = sub.add_parser("sweep-queries"); p.add_argument("--state", required=True); p.add_argument("--since")
    p = sub.add_parser("undo"); p.add_argument("--state", required=True)
    a = ap.parse_args(argv)

    if a.cmd == "new-state":
        out(json.loads(json.dumps(STATE)))
    elif a.cmd == "clean-plan":
        out(clean_plan(load(a.plan)))
    elif a.cmd == "set-plan":
        state, s = load(a.state), addr(a.sender)
        if not s:
            raise SystemExit("not an email address: " + a.sender)
        if is_protected(state, s):
            raise SystemExit(f"{s} is protected; unprotect it first")
        plan = clean_plan(load(a.plan))
        plan["status"] = "new"
        state.setdefault("plans", {})[s] = plan
        save(a.state, state)
        out({s: plan})
    elif a.cmd in ("protect", "unprotect"):
        state = load(a.state)
        who = [norm_protect(w) for w in a.who]
        bad = [w for w, n in zip(a.who, who) if not n]
        if bad:
            raise SystemExit("not an address or @domain: " + ", ".join(bad))
        cur = set(state.get("protected", []))
        cur = cur | set(who) if a.cmd == "protect" else cur - set(who)
        state["protected"] = sorted(cur)
        save(a.state, state)
        out({"protected": state["protected"]})
    elif a.cmd == "senders":
        cmd_senders(a)
    elif a.cmd == "decide":
        cmd_decide(a)
    elif a.cmd == "act":
        cmd_act(a)
    elif a.cmd == "record":
        cmd_record(a)
    elif a.cmd == "sweep-queries":
        cmd_sweep(a)
    elif a.cmd == "undo":
        cmd_undo(a)


if __name__ == "__main__":
    main()
