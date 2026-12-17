# The release workflow stamps each build with its version; this file is not committed back.
# Releases are automatic: each merge to main publishes the next version, one step up in the
# fourth number (3.0.0.7, 3.0.0.8, ...), worked out from the highest v* tag by
# packaging/next_version.py. For a bigger step, set this to e.g. "3.1.0.0" in a PR;
# the next release uses it if it is higher.
__version__ = "3.0.0.0"
