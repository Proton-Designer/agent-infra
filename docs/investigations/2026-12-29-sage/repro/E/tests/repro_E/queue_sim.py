"""Item 15: the hold rule against a pressure trace shaped like 27 Dec. The kernel rule is xnu's own (vm_pageout.c, xnu-12377.1.9):
warn when non-compressed < 50% of (non-compressed + compressor), back to normal only above 60%."""
import random
GB=16.0
def run(rule, hours=24, seed=1, job_gb=1.5, job_min=8, max_wait=20):
    random.seed(seed); level=1; q=[]; waits=[]; running=0; escal=0; reduced=0
    fixed=9.5 if True else 0   # wired + apps that nobody closes for hours
    for m in range(hours*60):
        # apps hold a steady set; from 00:30 to 09:30 a browser and idle sessions push 8.6 GB into the compressor's share
        comp = 6.4 if 30<=m<570 else 3.0
        wired=3.0
        noncomp=GB-wired-comp+random.uniform(-.25,.25)-(0.4 if running else 0)
        r=noncomp/(noncomp+comp)
        if level==1 and r<.5: level=2
        elif level==2 and r>.6: level=1
        if m%60==10: q.append(m)      # one test job an hour
        if running: running-=1
        if q and not running:
            w=m-q[0]
            go = level==1
            if rule=="bounded" and level==2 and w>=max_wait: go=True; reduced+=1
            if go: waits.append(w); q.pop(0); running=job_min
    return waits, [hours*60-x for x in q], reduced
for rule in ("today","bounded"):
    w,left,red=run(rule)
    s=sorted(w); print(f"{rule:8} jobs run {len(w)}  longest wait {max(s)/60:.1f} h  median {s[len(s)//2]} min  waits over 1 h: {sum(x>60 for x in s)}  run reduced under warn: {red}  still queued: {len(left)}")
# where the band sits, as `memory_pressure -Q` free % = non-compressed / total, for several wired sizes
for wired in (2,3,4.5,7.5):
    u=(GB-wired)/GB
    print(f"wired {wired:>4} GB of 16: warn starts below {50*u:.0f}% free, clears only above {60*u:.0f}%")
