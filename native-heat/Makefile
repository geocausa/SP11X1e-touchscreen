# SPDX-License-Identifier: GPL-2.0
KDIR ?= /lib/modules/$(shell uname -r)/build
PYTHON ?= python3
export PEN_DLL
KERNEL_RELEASE := $(strip $(shell cat "$(KDIR)/include/config/kernel.release" 2>/dev/null))
BUILD_DIR ?= $(abspath ../dist/native-heat)/$(KERNEL_RELEASE)

.PHONY: all stage clean
all: stage
	$(MAKE) -C "$(KDIR)" M="$(BUILD_DIR)" W=1 modules

stage:
	cd ../production-v1 && awk '$$2 == "mshw0485_touch.c"' SHA256SUMS.txt | sha256sum -c -
	mkdir -p "$(BUILD_DIR)"
	cp Kbuild ../production-v1/g6ts_classifier_profile.h ../src/g6ts_pen_ccp.[ch] \
		../src/g6ts_pen_stream.[ch] ../src/g6ts_pen_controls.[ch] \
		../src/g6ts_pen_physical.[ch] ../src/g6ts_pen_pressure.[ch] \
		../src/g6ts_pen_position.[ch] ../src/g6ts_pen_tilt.[ch] \
		../src/g6ts_pen_lifecycle.[ch] ../src/g6ts_pen_motion.[ch] \
		../src/g6ts_pen_report.[ch] ../src/g6ts_pen_filter.[ch] \
		../src/g6ts_pen_manager.[ch] ../src/g6ts_pen_palm.[ch] \
		../src/g6ts_pen_input.[ch] "$(BUILD_DIR)/"
	@if [ -n "$$PEN_DLL" ]; then \
		$(PYTHON) ../tools/read_pen_tuning.py --button-header "$$PEN_DLL"; \
	else \
		printf "%s\n" "#define G6TS_PEN_BUTTON_PROFILE NULL"; \
	fi > "$(BUILD_DIR)/g6ts_pen_button_profile.h.tmp"
	mv "$(BUILD_DIR)/g6ts_pen_button_profile.h.tmp" "$(BUILD_DIR)/g6ts_pen_button_profile.h"
	patch --batch --fuzz=0 -o "$(BUILD_DIR)/mshw0485_touch_core.c" \
		../production-v1/mshw0485_touch.c < touch-ingress.diff

clean:
	$(MAKE) -C "$(KDIR)" M="$(BUILD_DIR)" clean
