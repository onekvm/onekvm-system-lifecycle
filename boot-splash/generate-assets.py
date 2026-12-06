#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regenerate the shared Pro and Go RGB565 artwork."""

from generate_assets import build_assets, write_assets


if __name__ == "__main__":
    write_assets(build_assets())
