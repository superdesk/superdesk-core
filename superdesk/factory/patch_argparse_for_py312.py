import argparse


# Workaround for Flask-Script compatibility on Python 3.12.7+ (incl. 3.12.16).
# Python 3.12.7+ changed subparser handling in argparse so `namespace` can
# become `None` during `parse_known_args()`, causing `AttributeError` in
# unmaintained `Flask-Script` (`app_namespace.__dict__` / `no_ipython`).
_orig_parse_known_args = argparse.ArgumentParser.parse_known_args


def _safe_parse_known_args(self, args=None, namespace=None):
    return _orig_parse_known_args(self, args, argparse.Namespace() if namespace is None else namespace)


argparse.ArgumentParser.parse_known_args = _safe_parse_known_args  # type: ignore[method-assign]
