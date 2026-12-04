# SPDX-License-Identifier: GPL-2.0
KDIR ?= /lib/modules/$(shell uname -r)/build
KERNEL_RELEASE := $(strip $(shell cat "$(KDIR)/include/config/kernel.release" 2>/dev/null))
BUILD_DIR ?= $(abspath ../dist/native-heat)/$(KERNEL_RELEASE)

.PHONY: all stage clean
all: stage
	$(MAKE) -C "$(KDIR)" M="$(BUILD_DIR)" W=1 modules

stage:
	cd ../production-v1 && awk '$$2 == "mshw0485_touch.c"' SHA256SUMS.txt | sha256sum -c -
	mkdir -p "$(BUILD_DIR)"
	cp Kbuild ../production-v1/g6ts_classifier_profile.h ../src/g6ts_pen_ccp.[ch] \
		../src/g6ts_pen_stream.[ch] "$(BUILD_DIR)/"
	patch --batch --fuzz=0 -o "$(BUILD_DIR)/mshw0485_touch_core.c" \
		../production-v1/mshw0485_touch.c < touch-ingress.diff

clean:
	$(MAKE) -C "$(KDIR)" M="$(BUILD_DIR)" clean
