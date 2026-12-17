# The release workflow stamps each build with its version; this file is not committed back.
# Releases are automatic: each merge to main publishes the next minor version (3.1.0, 3.2.0, ...),
# worked out from the highest v* tag by packaging/next_version.py. To jump to a new major
# version, set this to e.g. "4.0.0" in a PR; the next release uses it if it is higher.
__version__ = "3.0.0"
