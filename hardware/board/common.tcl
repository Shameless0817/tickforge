# Run only from a new build directory. No hardware manager or device access.
if {![string match "2022.2*" [version -short]]} {error "expected Vivado 2022.2"}
set_param general.maxThreads 4
set here [file dirname [file normalize [info script]]]
set root [file dirname [file dirname $here]]
set part xcu50-fsvh2104-2-e
set kernel tickforge_selftest
if {![info exists ::env(TICKFORGE_PYTHON)]} {error "set TICKFORGE_PYTHON to Python 3.11+"}
exec env -u PYTHONHOME -u PYTHONPATH $::env(TICKFORGE_PYTHON) -B -c {
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from hardware.board.gen_config import generate
generate(Path(sys.argv[2]))
} $root [file join [pwd] generated]
source [file join [pwd] generated sources.tcl]
