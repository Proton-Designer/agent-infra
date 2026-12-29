"""Reviewer 3, item 17: the three `ps` failures. Who narrows ps to 80 columns: Linux, or pytest?"""
import os, subprocess, sys
A = "L" * 300
PROG = r'''
import subprocess,sys,os
if sys.argv[1]=="readline": import readline
p=subprocess.Popen(["sleep","20"]+[]) ; q=subprocess.Popen([sys.executable,"-c","import time;time.sleep(20)","L"*300])
from hub_teams import launcher
c=dict(launcher.list_processes())[q.pid]
print(len(c), os.environ.get("COLUMNS"), subprocess.run("echo $COLUMNS",shell=True,capture_output=True,text=True).stdout.strip())
p.kill();q.kill()
'''
def go(how):
    e = {k: v for k, v in os.environ.items() if k != "COLUMNS"}
    return subprocess.run([sys.executable, "-c", PROG, how], env=e, capture_output=True, text=True, cwd=os.getcwd()).stdout.split()
def test_the_supervisor_as_it_runs_in_production_on_linux_sees_whole_command_lines():
    assert int(go("plain")[0]) > 300
def test_importing_readline_as_pytest_does_is_what_cuts_it():
    n, _, inherited = (go("readline") + ["?"])[:3] if len(go("readline")) == 3 else (go("readline") + ["?"])[:3]
    print(go("readline")); assert int(n) <= 80
