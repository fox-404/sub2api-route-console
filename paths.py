#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置路径解析：敏感文件优先从 private/ 读，找不到再回退示例文件。

设计：
- private/ 存真实凭据（accounts.json / route_config.json / state.json 等），已 gitignore，不上传。
- 根目录保留 *.example.json 示例串，公开仓库里只有占位值。
- 本机若从公开仓库副本运行，也允许读取同级 sub2api-bot/private 的真实配置，
  以及同级 sub2api-bot 根目录的数据缓存（_plaza_full.json / model_prices.json 等）；
  这只是本地读取，不会把凭据写进公开仓库。
- 代码统一用 paths.cfg_path("accounts.json")。
"""
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PRIVATE_DIR = os.path.join(BASE_DIR, "private")
LOCAL_BASE_DIR = os.path.normpath(
    os.path.join(os.path.dirname(BASE_DIR), "sub2api-bot")
)
LOCAL_PRIVATE_DIR = os.path.join(LOCAL_BASE_DIR, "private")


def cfg_path(name):
    """返回配置文件路径，优先级：
    1) private/<name>（当前脚本目录的真实凭据，不上传）
    2) 同级 sub2api-bot/private/<name>（本机公开仓库副本调试用真实配置）
    3) 同级 sub2api-bot/<name>（本机公开仓库副本读取主项目数据缓存）
    4) <根目录>/<name>（旧布局兼容）
    5) <根目录>/<name>.example.json（公开仓库示例串，无真实凭据）
    """
    for directory in (PRIVATE_DIR, LOCAL_PRIVATE_DIR, LOCAL_BASE_DIR):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate):
            return candidate
    root = os.path.join(BASE_DIR, name)
    if os.path.isfile(root):
        return root
    example = os.path.join(BASE_DIR, name.replace(".json", "") + ".example.json")
    return example if os.path.isfile(example) else root


def models_path():
    """WorkBuddy 模型配置路径（含每个模型当前 key/url，属敏感文件）。"""
    return os.path.expanduser(os.path.join("~", ".workbuddy", "models.json"))
