"""飞书开放平台 HTTP 客户端（最小实现，Phase 2）。

只用 requests 调三条链路：tenant_access_token、发消息、多维表读写。
lark-oapi 的 WebSocket 长连接在 intake_feishu 里单独用。
"""
from __future__ import annotations

import logging
import time
from typing import Any

import requests

from . import config as C
from .secrets import get_secret

log = logging.getLogger(__name__)
BASE = "https://open.feishu.cn/open-apis"


class FeishuError(Exception):
    pass


class FeishuClient:
    def __init__(self, settings: dict | None = None):
        self.s = settings or C.load_settings()
        fs = self.s["feishu"]
        self.app_id: str = fs["app_id"]
        self._secret = get_secret(fs["app_secret_key"])
        self._tok: str | None = None
        self._tok_exp = 0.0
        self.bitable = self.s.get("bitable") or {}

    # ---- token ----
    def token(self) -> str:
        if self._tok and time.time() < self._tok_exp - 60:
            return self._tok
        r = requests.post(
            f"{BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self._secret},
            timeout=15,
        ).json()
        if r.get("code") != 0:
            raise FeishuError(f"取 tenant_access_token 失败：{r}")
        self._tok = r["tenant_access_token"]
        self._tok_exp = time.time() + int(r.get("expire", 7200))
        return self._tok

    def _h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}"}

    def get(self, path: str, **kw) -> dict:
        r = requests.get(BASE + path, headers=self._h(), timeout=20, **kw).json()
        if r.get("code") != 0:
            raise FeishuError(f"GET {path} → {r.get('code')} {r.get('msg')}")
        return r.get("data") or {}

    def post(self, path: str, body: dict | None = None, **kw) -> dict:
        r = requests.post(BASE + path, headers=self._h(), json=body or {}, timeout=20, **kw).json()
        if r.get("code") != 0:
            raise FeishuError(f"POST {path} → {r.get('code')} {r.get('msg')}")
        return r.get("data") or {}

    # ---- 消息 ----
    def send_text(self, receive_id: str, text: str, receive_id_type: str = "chat_id") -> str:
        """发纯文本；receive_id_type: chat_id（群/单聊会话 id）| open_id。返回 message_id。"""
        d = self.post(
            "/im/v1/messages?receive_id_type=" + receive_id_type,
            {"receive_id": receive_id, "msg_type": "text", "content": '{"text":%s}' % _json_str(text)},
        )
        return d["message_id"]

    def _post_content(self, text: str) -> str:
        """R-027：Markdown → 飞书 post content JSON 字符串。"""
        import json
        from .feishu_md import markdown_to_post
        return json.dumps(markdown_to_post(text), ensure_ascii=False)

    def send_post(self, receive_id: str, text: str,
                  receive_id_type: str = "chat_id") -> str:
        """R-027：富文本发送（Markdown 子集转 post）；失败自动降级纯文本原文。"""
        try:
            d = self.post(
                "/im/v1/messages?receive_id_type=" + receive_id_type,
                {"receive_id": receive_id, "msg_type": "post",
                 "content": self._post_content(text)},
            )
            return d["message_id"]
        except Exception as e:  # noqa: BLE001  格式问题绝不能挡住消息
            log.warning("post 发送失败，降级纯文本: %s", e)
            return self.send_text(receive_id, text, receive_id_type=receive_id_type)

    def reply_post(self, message_id: str, text: str,
                   reply_in_thread: bool = False) -> str:
        """R-027：富文本回复；失败自动降级纯文本原文。"""
        payload = {"msg_type": "post", "content": self._post_content(text)}
        if reply_in_thread:
            payload["reply_in_thread"] = True
        try:
            d = self.post(f"/im/v1/messages/{message_id}/reply", payload)
            return d["message_id"]
        except Exception as e:  # noqa: BLE001
            log.warning("post 回复失败，降级纯文本: %s", e)
            return self.reply_text(message_id, text, reply_in_thread=reply_in_thread)

    def send_image(self, receive_id: str, image_key: str, receive_id_type: str = "chat_id") -> str:
        d = self.post(
            "/im/v1/messages?receive_id_type=" + receive_id_type,
            {"receive_id": receive_id, "msg_type": "image", "content": '{"image_key":%s}' % _json_str(image_key)},
        )
        return d["message_id"]

    def send_file(self, receive_id: str, file_key: str, receive_id_type: str = "chat_id") -> str:
        d = self.post(
            "/im/v1/messages?receive_id_type=" + receive_id_type,
            {"receive_id": receive_id, "msg_type": "file", "content": '{"file_key":%s}' % _json_str(file_key)},
        )
        return d["message_id"]

    def reply_text(self, message_id: str, text: str, reply_in_thread: bool = False) -> str:
        """回复某条消息。reply_in_thread=True 时落在该消息的话题里，不刷屏（评审 §2②）。"""
        payload = {"msg_type": "text", "content": '{"text":%s}' % _json_str(text)}
        if reply_in_thread:
            payload["reply_in_thread"] = True
        d = self.post(f"/im/v1/messages/{message_id}/reply", payload)
        return d["message_id"]

    def upload_image(self, path: str) -> str:
        with open(path, "rb") as f:
            r = requests.post(
                f"{BASE}/im/v1/images", headers=self._h(),
                data={"image_type": "message"}, files={"image": f}, timeout=60,
            ).json()
        if r.get("code") != 0:
            raise FeishuError(f"上传图片失败：{r.get('code')} {r.get('msg')}")
        return r["data"]["image_key"]

    def upload_file(self, path: str, file_type: str = "pdf") -> str:
        with open(path, "rb") as f:
            r = requests.post(
                f"{BASE}/im/v1/files", headers=self._h(),
                data={"file_type": file_type, "file_name": path.replace("\\", "/").split("/")[-1]},
                files={"file": f}, timeout=120,
            ).json()
        if r.get("code") != 0:
            raise FeishuError(f"上传文件失败：{r.get('code')} {r.get('msg')}")
        return r["data"]["file_key"]

    def patch(self, path: str, body: dict) -> dict:
        r = requests.patch(BASE + path, headers=self._h(), json=body, timeout=20).json()
        if r.get("code") != 0:
            raise FeishuError(f"PATCH {path} → {r.get('code')} {r.get('msg')}")
        return r.get("data") or {}

    def put(self, path: str, body: dict) -> dict:
        r = requests.put(BASE + path, headers=self._h(), json=body, timeout=20).json()
        if r.get("code") != 0:
            raise FeishuError(f"PUT {path} → {r.get('code')} {r.get('msg')}")
        return r.get("data") or {}

    # ---- 多维表 ----
    def bitable_fields(self) -> list[dict]:
        """W-CAP21 步骤 1：改走 v1 列表 + 翻页（v3 要 base:field:read，机器人令牌实测被拒
        99991672；v1 用 bitable:app 即可读到全部列）。返回项形状
        field_name / type / ui_type / field_id / property / description。"""
        bt = self.bitable
        base = f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/fields"
        out: list[dict] = []
        token: str | None = None
        for _ in range(20):   # 保险上限，翻到底为止
            path = f"{base}?page_size=100" + (f"&page_token={token}" if token else "")
            d = self.get(path)
            out.extend(d.get("items") or [])
            token = d.get("page_token")
            if not d.get("has_more") or not token:
                break
        return out

    def bitable_views(self) -> list[dict]:
        """v1 视图列表（bitable:app 可读）。"""
        bt = self.bitable
        d = self.get(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/views?page_size=100")
        return d.get("items") or []

    def bitable_view(self, view_id: str) -> dict:
        """v1 视图详情：filter_info / hidden_fields / hierarchy_config。
        首验实测（表副本）：包裹在 {"view": {"property": …}} 里，此处解包。"""
        bt = self.bitable
        d = self.get(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/views/{view_id}")
        v = d.get("view") or d
        prop = v.get("property") or {}
        return {"filter_info": prop.get("filter_info"), "hidden_fields": prop.get("hidden_fields"),
                "hierarchy_config": v.get("hierarchy_config") or prop.get("hierarchy_config")}

    def bitable_create_fields(self, items: list[dict]) -> dict:
        """v1 字段新建（provision 用；未验证，首次在表副本上首验）。"""
        bt = self.bitable
        out = {}
        for it in items:
            out[str(it.get("field_name"))] = self.post(
                f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/fields", it)
        return out

    def bitable_update_field(self, field_id: str, body: dict) -> dict:
        """v1 字段改名/说明/公式（PUT …/fields/:id，字段 ID 不变）。"""
        bt = self.bitable
        return self.put(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/fields/{field_id}", body)

    def bitable_create_view(self, name: str, view_type: str = "grid") -> dict:
        bt = self.bitable
        return self.post(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/views",
                         {"view_name": name, "view_type": view_type})

    def bitable_update_view(self, view_id: str, body: dict) -> dict:
        """v1 视图改名/筛选/隐藏列（PATCH …/views/:id）。"""
        bt = self.bitable
        return self.patch(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/views/{view_id}", body)

    # ---- base/v3 视图接口（W-CAP21 ②，12-08 补充；99991672 由 provision 识别为无权限）----
    def bitable_v3_get(self, path: str) -> dict:
        """GET /base/v3/bases/:app/tables/:t/<path>（views、views/:id/{filter,group,sort,visible_fields}）。"""
        bt = self.bitable
        return self.get(f"/base/v3/bases/{bt['app_token']}/tables/{bt['table_id']}/{path.lstrip('/')}")

    def bitable_v3_put(self, path: str, body: dict) -> dict:
        """PUT /base/v3/bases/:app/tables/:t/<path>，请求体字段写名字（§1.5）。"""
        bt = self.bitable
        return self.put(f"/base/v3/bases/{bt['app_token']}/tables/{bt['table_id']}/{path.lstrip('/')}", body)

    def bitable_create_table(self, name: str, fields: list[dict]) -> dict:
        """v1 同 Base 建表（provision --new-table，Linux 迁移重建用）。"""
        bt = self.bitable
        return self.post(f"/bitable/v1/apps/{bt['app_token']}/tables",
                         {"table": {"name": name, "fields": fields}})


    def bitable_delete_records(self, record_ids: list[str]) -> dict:
        """v1 记录批量删除（batch_delete，一次 ≤500）。"""
        bt = self.bitable
        return self.post(
            f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/records/batch_delete",
            {"records": list(record_ids)})

    def bitable_list_records(self, field_names: tuple[str, ...] = ("申请单号", "发票号码")) -> list[dict]:
        """v1 records/search 全量翻页（page_size=500，page_token 翻到底）。
        返回 [{record_id, fields}]，fields 只含指定列（text 需要哪列传哪列）。"""
        bt = self.bitable
        body = {"field_names": list(field_names), "page_size": 500}
        out: list[dict] = []
        token: str | None = None
        for _ in range(100):   # 保险上限 5 万行
            path = (f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/records/search?page_size=500"
                    + (f"&page_token={token}" if token else ""))
            d = self.post(path, body)
            for it in d.get("items") or []:
                out.append({"record_id": it.get("record_id"), "fields": it.get("fields") or {}})
            token = d.get("page_token")
            if not d.get("has_more") or not token:
                break
        return out

    def bitable_find_record(self, request_id: str) -> str | None:
        """按 申请单号 找 record_id（本地 ledger 也会缓存 record_id，这里做兜底）。"""
        bt = self.bitable
        body = {"filter": {"conjunction": "and", "conditions": [
            {"field_name": "申请单号", "operator": "is", "value": [request_id]}]}}
        d = self.post(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/records/search?page_size=1", body)
        items = (d.get("items") or [])
        return items[0]["record_id"] if items else None

    def bitable_get_record(self, request_id: str, record_id: str | None = None) -> dict | None:
        """W-CAP16 ④：读整条记录（只读核对用）：{record_id, fields}。
        有 record_id 优先 GET /records/{id}（同单号重复行时比对不跑偏），
        取不到再退回按申请单号 search。"""
        bt = self.bitable
        if record_id:
            try:
                d = self.get(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/records/{record_id}")
                rec = d.get("record") or d.get("data", {}).get("record") or {}
                if rec.get("fields") is not None:
                    return {"record_id": rec.get("record_id") or record_id,
                            "fields": rec.get("fields") or {}}
            except Exception:  # noqa: BLE001   记录被删/权限变化 → 退回 search
                pass
        body = {"filter": {"conjunction": "and", "conditions": [
            {"field_name": "申请单号", "operator": "is", "value": [request_id]}]}}
        d = self.post(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/records/search?page_size=1", body)
        items = (d.get("items") or [])
        if not items:
            return None
        return {"record_id": items[0]["record_id"], "fields": items[0].get("fields") or {}}

    def bitable_upsert(self, fields: dict[str, Any], record_id: str | None = None) -> str:
        """有 record_id 则更新，否则新建；返回 record_id。"""
        bt = self.bitable
        if record_id:
            self.put(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/records/{record_id}", {"fields": fields})
            return record_id
        d = self.post(f"/bitable/v1/apps/{bt['app_token']}/tables/{bt['table_id']}/records", {"fields": fields})
        rec = d.get("record") or {}
        return rec.get("record_id", "")

    def post_multipart(self, path: str, data: dict, files: dict) -> dict:
        """上传素材（drive/v1/medias/upload_all 等 multipart 接口）。"""
        r = requests.post(BASE + path, headers=self._h(), data=data, files=files, timeout=120).json()
        if r.get("code") != 0:
            raise FeishuError(f"POST {path} → {r.get('code')} {r.get('msg')}")
        return r.get("data") or {}


def _json_str(s: str) -> str:
    import json
    return json.dumps(s, ensure_ascii=False)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    c = FeishuClient()
    print("token ok:", bool(c.token()))
    info = requests.get(BASE + "/bot/v3/info", headers=c._h(), timeout=15).json()
    print("bot:", info.get("app_name"), "activate:", info.get("activate_status"), "code", info.get("code"), info.get("msg") or "")
    try:
        fl = c.bitable_fields()
        print("bitable fields via bot:", len(fl), [f["name"] for f in fl][:6], "...")
    except FeishuError as e:
        print("bitable via bot FAILED:", e)
