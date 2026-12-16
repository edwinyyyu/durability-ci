"""Run every protocol in a directory and check the state after each step, without a crash."""
import sys, tempfile
from pathlib import Path
import workload as w
P=[*(p+", set journal_mode=PERSIST" for p in w.SPARE_PROTOCOLS),*(p+", set journal_mode=WAL" for p in w.TURBOVEC_PROTOCOLS),"save holding the old index open, set journal_mode=WAL","save with the old index set aside, set journal_mode=WAL","save into a numbered file, another writer flushes first, set journal_mode=WAL","SQLite commits only, set journal_mode=WAL","save into a numbered file, set journal_mode=PERSIST","publish in a new directory, its creation not flushed","publish","publish in a new directory","publish without the flush after the rename","publish without the flush before the rename","SQLite commits only","save with a flushed rename","save with a flushed rename, another writer flushes between them","save into a numbered file","save with a flushed rename, file then directory","save with a flushed rename, directory then file"]
for p in P:
    with tempfile.TemporaryDirectory() as d:
        r=w.Workload(Path(d),"t"); r.create(p); seen=[]
        r.run(p,lambda s: seen.append((s,w.verdict(Path(d),"t",p) if not p.startswith("publish") else w.verdict(Path(d),"t",p))))
        print(p); [print("   ",a,"=>",b) for a,b in seen]
