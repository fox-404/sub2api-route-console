#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置路径解析：敏感文件优先从 private/ 读，找不到再回退根目录示例文件。

设计：
- private/ 存真实凭据（accounts.json / route_config.json / state.json 等），已 gitignore，不上传。
- 根目录保留 *.example.json 示例串，公开仓库里只有占位值。
- 代码统一用 paths.cfg_path("accounts.json")，本地照常用真实配置，别人 clone 后用示例配置也能跑。
"""
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PRIVATE_DIR = os.path.join(BASE_DIR, "private")


def cfg_path(name):
    """返回配置文件路径，优先级：
    1) private/<name>（真实凭据，本地专用，不上传）
    2) <根目录>/<name>（旧布局兼容）
    3) <根目录>/<name>.example.json（公开仓库示例串，无真实凭据）
    """
    private = os.path.join(PRIVATE_DIR, name)
    if os.path.isfile(private):
        return private
    root = os.path.join(BASE_DIR, name)
    if os.path.isfile(root):
        return root
    example = os.path.join(BASE_DIR, name.replace(".json", "") + ".example.json")
    return example if os.path.isfile(example) else root


def models_path():
    """WorkBuddy 模型配置路径（含每个模型当前 key/url，属敏感文件）。"""
    return os.path.expanduser(os.path.join("~", ".workbuddy", "models.json"))
