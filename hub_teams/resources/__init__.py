"""RESOURCE-MANAGER step 1, watch and know: a small program of its own that reads this machine and writes `resources.json`
(what is used, who holds it, what looks left over, the level) and one history line a minute (`history.py`).

It only READS: nothing is stopped, deleted, restarted or changed but its own two files in the supervisor's folder. No model is in
the loop and no hub is needed. A reading that fails is None ("not known") and never counts as calm. No command line is ever
written: programs are named by the executable the kernel runs (`host_metrics.process_name`) or by a fixed label."""
