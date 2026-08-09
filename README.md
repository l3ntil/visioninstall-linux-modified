

# visioninstall-linux-modified

>>> [!warning] Use at your own risk! 

This is a community-maintained project and more than likely has some issues.

Before using this patch, make sure you're willing to accept the risks that come iwth it. It is unlikely to brick your Datapath cards but you can never be too careful!

>>>

This project contains a patch that allows the [Datapath VisionInstall](https://www.datapathsoftware.com/downloads/?_sft_releases=current&_sft_product_category=vision-capture-cards) drivers to run on newer Linux kernel versions than are officially supported.

## Installation

1. Ensure you have the following packages installed:

* `base-devel`
* `linux-headers`
* `make`
* `pahole`
* `qt5-base`

**NOTE: These packages are specific to Arch Linux. 
If you're not using Arch Linux, you will need to install the equivalent packages provided by your distribution.**

2. Clone this repository:

```shell
git clone --branch v0.1.0 https://gitlab.com/l3ntil/visioninstall-linux-modified.git
```

3. Enter the cloned repository:

```shell
cd visioninstall-linux-modified
```

4. Run the `install` target:

```shell
make install
```

5. You're done!

## Development

### Setting Up

1. Ensure you have the following packages listed in the [Installation section](#installation) installed on your local machine.

2. Clone the repository:

```shell
git clone git@gitlab.com:l3ntil/visioninstall-linux-modified.git
```

3. Enter the repository:

```shell
cd visioninstall-linux-modified
```

4. Run the `init` target to download the stack VisionInstall driver and apply the local patch:

```shell
make init
```

5. Once you've made your changes, run the `install` target to install the modified module locally:

```shell
make install-local
```

### Refreshing the Patch File

This project uses `git diff` to generate patch files for any changes made to the local `driver` directory.

Before committing changes, be sure to run `make generate-patch` to refresh the patch file with your local changes.
This is necessary because the `driver` directory is NOT tracked by Git.

**NOTE: In the future this will be validated automatically with pre-commit hooks.**
