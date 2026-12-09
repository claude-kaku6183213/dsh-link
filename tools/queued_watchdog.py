#!/usr/bin/env python3
"""Queued-fix watchdog — FINAL METHOD (user-verified on live account):

    Push -> sirf 10 sec wait -> RUNNING nahi aaya to DELETE + RE-PUSH -> repeat
    (delete us kernel ke SAARE sessions maar deta hai — zombie + running dono)
    Rule: kisi bhi waqt EK hi session ho. RUNNING aate hi standby-watch.

Kyun? Batch run ya to 10 sec me RUNNING jata hai, ya kabhi nahi jata — queue me
latka run zombie ban jata hai aur account ke slots kha jata hai (limit 5, phone
verification ke baad; pehle 1). Public API se cancel ke liye numeric
kernel_session_id chahiye jo Kaggle expose nahi karta — delete+recreate hi
saaf rasta hai. Startup pe bhi method ek baar chalti hai = guaranteed single
fresh session (purane zombies + running sab clean).

Zaruri: --push-dir me kernel-metadata.json (id_no ho to watchdog khud hata dega)
+ code file (injected secrets ke saath — API-push ko Kaggle Secrets nahi milte).

Usage:
    python3 tools/queued_watchdog.py owner/slug --push-dir /path/pushdir
    python3 tools/queued_watchdog.py owner/slug --push-dir DIR --grace 10 --tg-token 123:AA --tg-chat 456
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

GRACE_SEC = 10        # user-verified: 10 sec ke andar RUNNING, warna kabhi nahi
MAX_CYCLES = 40
STANDBY_POLL_SEC = 60


def log(msg):
    print(f"[{time.strftime('%d-%b %H:%M:%S')}] {msg}", flush=True)


class Watchdog:
    def __init__(self, ref, push_dir, tg_token=None, tg_chat=None,
                 grace=GRACE_SEC, max_cycles=MAX_CYCLES, dry_run=False):
        self.ref = ref
        self.push_dir = push_dir
        self.tg_token = tg_token
        self.tg_chat = tg_chat
        self.grace = grace
        self.max_cycles = max_cycles
        self.dry_run = dry_run
        self.running_announced = False
        mp = os.path.join(push_dir, "kernel-metadata.json")
        if os.path.exists(mp):
            m = json.load(open(mp))
            dropped = [k for k in ("id_no", "docker_image", "machine_shape") if k in m]
            if dropped:
                for k in dropped:
                    m.pop(k)
                json.dump(m, open(mp, "w"))
                log(f"metadata se hata diya ({', '.join(dropped)}) — recreate-safe ({mp})")

    # ------------------------------------------------------------ notify
    def tg_notify(self, text):
        if not (self.tg_token and self.tg_chat):
            log(f"tg skip: {text}")
            return
        data = urllib.parse.urlencode({"chat_id": self.tg_chat, "text": text[:3900]}).encode()
        for _ in range(3):
            try:
                urllib.request.urlopen(urllib.request.Request(
                    f"https://api.telegram.org/bot{self.tg_token}/sendMessage", data=data), timeout=20)
                log("tg sent")
                return
            except Exception as e:
                log(f"tg retry: {type(e).__name__}: {str(e)[:60]}")
                time.sleep(3)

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

    def delete(self):
        if self.dry_run:
            log("[dry-run] delete skip")
            return
        try:
            r = subprocess.run(["kaggle", "kernels", "delete", self.ref, "--yes"],
                               capture_output=True, text=True, timeout=120)
            out = (r.stdout + r.stderr).strip()
            log(f"delete: {out[-120:] if out else '(no output)'}")
        except subprocess.TimeoutExpired:
            log("delete: timeout")

    def push_once(self):
        if self.dry_run:
            log("[dry-run] push skip")
            return True, "dry-run"
        for attempt in range(1, 5):
            try:
                r = subprocess.run(["kaggle", "kernels", "push", "-p", self.push_dir],
                                   capture_output=True, text=True, timeout=600)
            except subprocess.TimeoutExpired:
                return False, "push timeout"
            out = (r.stdout + r.stderr).strip()
            if r.returncode == 0 and "successfully pushed" in out:
                return True, out[-140:]
            log(f"push fail (attempt {attempt}): {out[-160:]}")
            if "count of 5" in out.upper():
                return False, out[-160:]
            time.sleep(5 * attempt)
        return False, "push: 4 attempts fail"

    # ------------------------------------------------------------ FINAL METHOD
    def method(self):
        """delete -> push -> 10s -> RUNNING? nahi to dobara. Single session guarantee."""
        for cycle in range(1, self.max_cycles + 1):
            log(f"--- cycle {cycle}: delete (saare sessions mar gaye) ---")
            self.delete()
            time.sleep(3)
            ok, out = self.push_once()
            log(f"push: {'ok' if ok else 'FAIL'} | {out}")
            if not ok:
                time.sleep(10)
                continue
            time.sleep(self.grace)
            st = self.status()
            log(f"+{self.grace}s status = {st}")
            if st == "RUNNING":
                log(f">>> RUNNING (cycle {cycle}) — single fresh session live")
                return True
            if cycle % 10 == 0:
                self.tg_notify(f"⚠️ {self.ref}: {cycle} cycles, abhi tak RUNNING nahi (method chalu).")
        self.tg_notify(f"❌ {self.ref}: {self.max_cycles} cycles me bhi RUNNING nahi hua. Manual dekho.")
        return False

    # ------------------------------------------------------------ main loop
    def run(self):
        log(f"=== queued watchdog start ({self.ref}, grace={self.grace}s) ===")
        if self.method():
            self.tg_notify(f"✅ {self.ref} RUNNING (single fresh session). Standby/active watch chalu.")
            self.running_announced = True
        while True:
            st = self.status()
            if st == "RUNNING":
                if not self.running_announced:
                    self.running_announced = True
                    self.tg_notify(f"✅ {self.ref} RUNNING (watch chalu).")
                time.sleep(STANDBY_POLL_SEC)
                continue
            self.running_announced = False
            if st in ("COMPLETE", "CANCEL_ACKNOWLEDGED", "CANCEL_REQUESTED"):
                # #3: notebook khud complete/cancel hua (shutdown/handoff/user-stop)
                # — dobara chalana shutdown ka matlab hi bekaar karta hai.
                log(f"status {st} — intentional end lag raha hai; watchdog exit (resurrect nahi karta)")
                self.tg_notify(f"ℹ️ {self.ref}: {st} — watchdog band (dobara chalu karne ke liye dobara launch karo).")
                return
            log(f"status {st} — method dobara")
            if self.method():
                self.tg_notify(f"✅ {self.ref} wapas RUNNING (single fresh session).")
                self.running_announced = True
            time.sleep(30)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ref", help="owner/slug (e.g. kakusingh441/dsh-runner-b)")
    ap.add_argument("--push-dir", required=True,
                    help="dir with kernel-metadata.json + code file (injected secrets ke saath)")
    ap.add_argument("--grace", type=int, default=GRACE_SEC,
                    help="push ke baad kitne sec RUNNING ka wait (default 10)")
    ap.add_argument("--max-cycles", type=int, default=MAX_CYCLES)
    ap.add_argument("--tg-token", default=os.environ.get("TG_TOKEN"))
    ap.add_argument("--tg-chat", default=os.environ.get("TG_CHAT_ID"))
    ap.add_argument("--dry-run", action="store_true", help="kuch push/delete nahi, sirf status poll")
    args = ap.parse_args()
    Watchdog(args.ref, args.push_dir, args.tg_token, args.tg_chat,
             args.grace, args.max_cycles, args.dry_run).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
