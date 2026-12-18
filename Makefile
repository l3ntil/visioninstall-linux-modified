PYTHON ?= python3
ROOT_DIR := $(CURDIR)

VISIONINSTALL_DRIVER_DIR ?= $(ROOT_DIR)/driver
VISIONINSTALL_PATCH_FILE ?= $(ROOT_DIR)/driver.patch
BUILD_DIR ?= $(ROOT_DIR)/.build/driver
ARTIFACT_DIR ?= $(ROOT_DIR)/artifacts

KERNELRELEASE ?= $(shell uname -r)
JOBS ?= 2

VISION = $(PYTHON) "$(ROOT_DIR)/scripts/vision.py"
SOURCE_ARGS = --source "$(VISIONINSTALL_DRIVER_DIR)" --patch "$(VISIONINSTALL_PATCH_FILE)"
COMMON = $(SOURCE_ARGS) --build-dir "$(BUILD_DIR)"

.NOTPARALLEL:
.DEFAULT_GOAL := help

.PHONY: help init download-driver apply-patch generate-patch verify-patch
.PHONY: prepare clean build install install-local doctor snapshot
.PHONY: cloud-build cloud-destroy package dkms-package

help:
	@echo 'Keep live DMA disabled on affected E2S cards.'
	@echo
	@echo 'snapshot        List PCI devices without loading the driver'
	@echo 'init            Download and patch the vendor sources'
	@echo 'doctor          Check build requirements'
	@echo 'build           Compile a copy of the driver'
	@echo 'install         Install the module. It may load at boot.'
	@echo 'clean           Remove the build directory'
	@echo
	@echo 'generate-patch  Export changes from the driver checkout'
	@echo 'verify-patch    Compare the checkout with a freshly applied patch'

init:
	@$(VISION) init $(COMMON)

download-driver:
	@$(VISION) download $(COMMON)

apply-patch:
	@$(VISION) apply $(COMMON)

generate-patch:
	@$(VISION) export $(COMMON)

verify-patch:
	@$(VISION) verify $(COMMON)

prepare:
	@$(VISION) prepare $(COMMON)

clean:
	@$(VISION) clean $(COMMON)

build install:
	@$(VISION) $@ $(COMMON) --kernel "$(KERNELRELEASE)" --jobs "$(JOBS)"

install-local: install

doctor:
	@$(VISION) doctor $(COMMON) --kernel "$(KERNELRELEASE)"

snapshot:
	@$(PYTHON) "$(ROOT_DIR)/scripts/e2s_snapshot.py"

cloud-build: verify-patch
	@$(PYTHON) "$(ROOT_DIR)/hack/cloud.py" build --normal-only \
		--patch "$(VISIONINSTALL_PATCH_FILE)" --source "$(VISIONINSTALL_DRIVER_DIR)" \
		--output "$(ARTIFACT_DIR)/cloud"

cloud-destroy:
	@test -n "$(STATE)" || { echo 'STATE=/path/to/state.json required' >&2; exit 1; }

	@$(PYTHON) "$(ROOT_DIR)/hack/cloud.py" destroy --state "$(STATE)"

package dkms-package:
	@test -n "$(VERSION)" || { echo 'VERSION required' >&2; exit 1; }

	@$(PYTHON) "$(ROOT_DIR)/scripts/package.py" source $(SOURCE_ARGS) \
		--output "$(ARTIFACT_DIR)/visioninstall-$(if $(filter dkms-package,$@),dkms-)$(VERSION).tar.gz" \
		--version "$(VERSION)" $(if $(filter dkms-package,$@),--dkms)
