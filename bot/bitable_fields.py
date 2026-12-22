# -*- coding: utf-8 -*-
"""W-CAP21 ③ 列名财务化：逻辑列名 ↔ 线上列名解析器（纯逻辑，热路径不读 config）。

别名表以本模块常量为单一来源；config/bitable_fields.json 的 legacy_names 与
LEGACY_TO_FINANCE 一致，由用例守住（tests/test_wcap21_field_naming.py）。
"""
from __future__ import annotations

LEGACY_TO_FINANCE = {
    "主体": "开票主体",
    "票类": "发票类型",
    "项目明细": "开票项目",
    "单据号": "业务单据号",
    "含税口径": "金额口径",
    "来源": "申请来源",
    "测试": "测试单",
}
FINANCE_TO_LEGACY = {v: k for k, v in LEGACY_TO_FINANCE.items()}


class FieldNamer:
    """按线上实际列名决定写新名还是旧名；读不到字段表时按 naming 兜底（默认旧名）。

    - live_names 可得：新名在 → 新名；只有旧名 → 旧名；两个都在 → 按 naming 取并告警一次；
      两个都没有 → 旧名（写入会失败，由同步告警与 bitable check 暴露）。
    - live_names=None：按 naming（settings.bitable.field_naming，默认 legacy）。
    """

    def __init__(self, live_names: frozenset[str] | None, naming: str = "legacy"):
        self.naming = naming if naming in ("legacy", "finance") else "legacy"
        if self.naming != naming:
            pass  # 非法值已在 validate_settings 拦；这里静默兜底
        self.live = live_names
        self._warned = False
        # 每个逻辑列 → 决定的线上名（逻辑名 = 财务名）
        self._resolved: dict[str, str] = {}
        for legacy, finance in LEGACY_TO_FINANCE.items():
            self._resolved[finance] = self._pick(finance, legacy)

    def _pick(self, finance: str, legacy: str) -> str:
        want = finance if self.naming == "finance" else legacy
        if self.live is None:
            return want
        has_f, has_l = finance in self.live, legacy in self.live
        if has_f and has_l:
            if not self._warned:
                import logging
                logging.getLogger(__name__).warning(
                    "线上同时存在新旧列名（%s/%s），按 field_naming=%s 取 %s", legacy, finance, self.naming, want)
                self._warned = True
            return want
        if has_f:
            return finance
        if has_l:
            return legacy
        return want   # 都没有：按 naming 兜底，写入失败由同步告警暴露

    def col(self, logical: str) -> str:
        """组装侧用的线上列名（逻辑名 = 财务名；非改名列原样返回）。"""
        return self._resolved.get(logical, logical)

    def select_name(self, name: str) -> str:
        """配置名 → 线上名（provision 用，新旧都认）。"""
        if self.live is None:
            return name
        if name in self.live:
            return name
        legacy = FINANCE_TO_LEGACY.get(name)
        if legacy and legacy in self.live:
            return legacy
        return name
