#!/usr/bin/env python3
"""Queued-fix watchdog — "notebook QUEUED me fas gaya" problem ka automatic fix.

Problem (4-5 din wala): batch run QUEUED me atak jata hai kyunki account ke
zombie/stuck sessions slots kha rahe hote hain (limit: phone verification ke
baad 5, pehle 1). Public API se cancel ke liye numeric kernel_session_id
chahiye jo Kaggle kahin expose nahi karta — isliye ye watchdog cancel ki
jagah ye ladder use karta hai:

  1. RUNNING  -> TG notify + standby health-check (gira to wapas start)
  2. QUEUED   -> N min tak normal wait, phir har M min re-push
                 (naya version = fresh queue position; push "count of 5"
                 error de to slots full hain -> nuclear)
  3. NUCLEAR  -> `kaggle kernels delete` + fresh push (same slug recreate)
                 — kernel ke saare stuck sessions mar jaate hain, slots free

Zaruri: --push-dir me kernel-metadata.json (id_no ho to watchdog khud
hata dega — deleted kernel recreate ke liye clean chahiye) + code file.

Usage:
    python3 tools/queued_watchdog.py owner/slug --push-dir /path/pushdir
    python3 tools/queued_watchdog.py owner/slug --push-dir /path --tg-token 123:AA... --tg-chat 456
    KAGGLE_USERNAME=... KAGGLE_KEY=... python3 tools/queued_watchdog.py ...
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

QUEUED_NORMAL_SEC = 15 * 60      # itna QUEUED normal maano
QUEUED_REPUSH_SEC = 5 * 60       # uske baad har itne min me re-push
QUEUED_NUCLEAR_SEC = 45 * 60     # itna stuck -> delete + recreate
STANDBY_POLL_SEC = 5 * 60
POLL_SEC = 30


def log(msg):
    print(f"[{time.strftime('%d-%b %H:%M:%S')}] {msg}", flush=True)


class Watchdog:
    def __init__(self, ref, push_dir, tg_token=None, tg_chat=None,
                 queued_normal=QUEUED_NORMAL_SEC, queued_repush=QUEUED_REPUSH_SEC,
                 queued_nuclear=QUEUED_NUCLEAR_SEC, dry_run=False):
        self.ref = ref
        self.push_dir = push_dir
        self.tg_token = tg_token
        self.tg_chat = tg_chat
        self.queued_normal = queued_normal
        self.queued_repush = queued_repush
        self.queued_nuclear = queued_nuclear
        self.dry_run = dry_run
        self.queued_since = None
        self.last_repush = 0.0
        self.last_standby_repush = 0.0
        self.nuclear_done_at = 0.0
        self.running_announced = False
        # recreate ke liye metadata se stale id_no hamesha hatao
        mp = os.path.join(push_dir, "kernel-metadata.json")
        if os.path.exists(mp):
            m = json.load(open(mp))
            if "id_no" in m:
                m.pop("id_no")
                json.dump(m, open(mp, "w"))
                log(f"metadata se id_no hata diya ({mp})")

    # ------------------------------------------------------------ notify
    def tg_notify(self, text):
        if not (self.tg_token and self.tg_chat):
            log(f"tg skip: {text}")
            return
        data = urllib.parse.urlencode({"chat_id": self.tg_chat, "text": text[:3900]}).encode()
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{self.tg_token}/sendMessage", data=data), timeout=20)
            log("tg sent")
        except Exception as e:
            log(f"tg fail: {type(e).__name__}: {str(e)[:80]}")

    # ------------------------------------------------------------ kaggle
    def status(self):
        try:
            r = subprocess.run(["kaggle", "kernels", "status", self.ref],
                               capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return "TIMEOUT"
        out = (r.stdout + r.stderr).strip().upper()
        for s in ("RUNNING", "QUEUED", "COMPLETE", "ERROR",
                  "CANCEL_ACKNOWLEDGED", "CANCEL_REQUESTED"):
            if s in out:
                return s
        return "GONE"

    def push(self):
        if self.dry_run:
            log("[dry-run] push skip")
            return True, "dry-run"
        try:
            r = subprocess.run(["kaggle", "kernels", "push", "-p", self.push_dir],
                               capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            return False, "push timeout"
        out = (r.stdout + r.stderr).strip()
        return (r.returncode == 0 and "successfully pushed" in out), out[-220:]

    def nuclear(self):
        log("NUCLEAR: delete + recreate")
        if self.dry_run:
            log("[dry-run] nuclear skip")
            return
        r = subprocess.run(["kaggle", "kernels", "delete", self.ref, "--yes"],
                           capture_output=True, text=True, timeout=120)
        log(f"delete: {(r.stdout + r.stderr).strip()[-150:]}")
        time.sleep(10)
        ok, out = self.push()
        log(f"recreate push: {'ok' if ok else 'FAIL'} | {out}")

    # ------------------------------------------------------------ main loop
    def run(self):
        log(f"=== queued watchdog start ({self.ref}) ===")
        while True:
            st = self.status()
            now = time.time()
            if st == "RUNNING":
                self.queued_since = None
                if not self.running_announced:
                    self.running_announced = True
                    log(">>> RUNNING!")
                    self.tg_notify(f"✅ {self.ref} RUNNING ho gaya (watchdog).")
                time.sleep(STANDBY_POLL_SEC)
                continue
            self.running_announced = False
            if st == "QUEUED":
                if self.queued_since is None:
                    self.queued_since = now
                q = now - self.queued_since
                if q > self.queued_nuclear and now - self.nuclear_done_at > self.queued_nuclear:
                    log(f"QUEUED {int(q)}s — nuclear (delete+recreate)")
                    self.nuclear()
                    self.nuclear_done_at = now
                    self.queued_since = None
                    time.sleep(60)
                    continue
                if q > self.queued_normal and now - self.last_repush > self.queued_repush:
                    self.last_repush = now
                    log(f"QUEUED {int(q)}s — re-push (queue reset)")
                    ok, out = self.push()
                    log(f"push: {'ok' if ok else 'FAIL'} | {out}")
                    if ok:
                        # naya version = nayi queue life; timer reset
                        self.queued_since = now
                        time.sleep(30)
                        continue
                    if not ok and "count of 5" in out:
                        self.nuclear()
                        self.nuclear_done_at = now
                        self.queued_since = None
                        time.sleep(60)
                        continue
                elif int(q) % 120 < POLL_SEC:
                    log(f"QUEUED {int(q)}s — normal wait")
            else:
                if now - self.last_standby_repush > self.queued_repush:
                    self.last_standby_repush = now
                    log(f"status {st} — re-push")
                    ok, out = self.push()
                    log(f"push: {'ok' if ok else 'FAIL'} | {out}")
            time.sleep(POLL_SEC)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ref", help="owner/slug (e.g. kakusingh441/dsh-runner-b)")
    ap.add_argument("--push-dir", required=True,
                    help="dir with kernel-metadata.json + code file (injected secrets ke saath)")
    ap.add_argument("--tg-token", default=os.environ.get("TG_TOKEN"))
    ap.add_argument("--tg-chat", default=os.environ.get("TG_CHAT_ID"))
    ap.add_argument("--queued-normal", type=int, default=QUEUED_NORMAL_SEC)
    ap.add_argument("--queued-repush", type=int, default=QUEUED_REPUSH_SEC)
    ap.add_argument("--queued-nuclear", type=int, default=QUEUED_NUCLEAR_SEC)
    ap.add_argument("--dry-run", action="store_true", help="kuch push/delete nahi, sirf status poll")
    args = ap.parse_args()
    Watchdog(args.ref, args.push_dir, args.tg_token, args.tg_chat,
             args.queued_normal, args.queued_repush, args.queued_nuclear,
             args.dry_run).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
