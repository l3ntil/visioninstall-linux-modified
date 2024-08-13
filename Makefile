# The URL to download the official Vision drivers from
DRIVER_URL ?= https://www.datapathsoftware.com/supportdownloads/linux/vision-driver-app/VisionInstall-7.28.0.7402.tar.gz

# The ansible-playbook arguments to use with the cloud-build and cloud-destroy targets.
ANSIBLE_ARGS ?=

# Configuration for the cloud-build and cloud-destroy targets below.
export ANSIBLE_HOST_KEY_CHECKING=False
export ANSIBLE_STDOUT_CALLBACK=debug

# The root directory of this project
ROOT_DIR := $(realpath $(dir $(abspath $(lastword $(MAKEFILE_LIST)))))

# The path to a copy of the VisionInstall driver.
VISIONINSTALL_DRIVER_DIR ?= $(ROOT_DIR)/driver

# The path to the patch file containing this project's changes
VISIONINSTALL_PATCH_FILE ?= $(ROOT_DIR)/driver.patch

# Fully installs this driver on the local machine.
.PHONY: install
install: clean download-driver apply-patch install-local

# Cleans all temporary directories (NOTE: THIS WILL DESTROY THE DRIVER DIRECTORY).
.PHONY: clean
clean:
	@rm -rf $(VISIONINSTALL_DRIVER_DIR)

# Installs the local driver present in the driver directory.
.PHONY: install-local
install-local:
	@cd $(VISIONINSTALL_DRIVER_DIR) && ./scripts/install.kernel -s

	@if [[ ! -f $(VISIONINSTALL_DRIVER_DIR)/install.log ]]; then \
	    echo "File install.log not found, assuming successful installation."; \
	    exit 0; \
	fi && \
	if grep -q "FAILED" $(VISIONINSTALL_DRIVER_DIR)/install.log; then \
       echo "An error has occurred when installing the patched VisionInstall Driver."; \
       echo "See $(VISIONINSTALL_DRIVER_DIR)/install.log for more details."; \
       exit 1; \
    else \
       echo "Successfully installed patched VisionInstall driver."; \
    fi

# Attempts to build the driver in a cloud VM (Linode).
# This is primarily use for CI/nightly testing purposes.
.PHONY: cloud-build
cloud-build:
	@ansible-playbook $(ANSIBLE_ARGS) hack/cloud-build.yaml

# Attempts to build the driver in a cloud VM (Linode).
# This is primarily use for CI/nightly testing purposes.
.PHONY: cloud-destroy
cloud-destroy:
	@ansible-playbook $(ANSIBLE_ARGS) hack/cloud-destroy.yaml

# Init initializes downloads the stock VisionInstall to the drivers path and applies the local patch file.
.PHONY: init
init: download-driver apply-patch

# Downloads the pinned VisionInstall driver, extracts it to the driver directory,
# and creates an initial git commit.
.PHONY: download-driver
download-driver: clean
	@mkdir -p $(VISIONINSTALL_DRIVER_DIR) && \
		curl -L $(DRIVER_URL) | tar -zx -C $(VISIONINSTALL_DRIVER_DIR) && \
		cd $(VISIONINSTALL_DRIVER_DIR) && git init && \
		git config commit.gpgsign false && \
		git config user.name "Datapath" && \
		git config user.email "foo@datapathltd.com" && \
		git add . && \
		git commit -a -m "Driver Clone" --allow-empty && \
		cp $(ROOT_DIR)/hack/driver.gitignore $(VISIONINSTALL_DRIVER_DIR)/.gitignore

# Applies the local `driver.patch` file to the local driver directory.
.PHONY: apply-patch
apply-patch:
	@git -C "$(VISIONINSTALL_DRIVER_DIR)" apply --reject --whitespace=fix $(VISIONINSTALL_PATCH_FILE)

# Generates a local `driver.patch` file from the local driver directory.
.PHONY: generate-patch
generate-patch:
	@cd $(VISIONINSTALL_DRIVER_DIR) && git add . && git reset -- .gitignore
	@git -C "$(VISIONINSTALL_DRIVER_DIR)" diff \
		$(shell git -C $(VISIONINSTALL_DRIVER_DIR) rev-list --max-parents=0 HEAD) > $(VISIONINSTALL_PATCH_FILE)

$(VISIONINSTALL_DRIVER_DIR): download-driver

$(VISIONINSTALL_DRIVER_UPSTREAM_DIR): download-driver
