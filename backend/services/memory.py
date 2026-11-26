# -*- coding: utf-8 -*-
"""
Memory Service - 用户记忆与画像管理
负责持久化用户偏好、投资风格、历史关注等长期记忆
"""

import logging
import threading
from typing import Dict, List, Optional, Any
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
import re
import tempfile
from uuid import uuid4

from backend.utils.strict_json import json_load_strict
from backend.utils.quote import safe_int
from backend.services.profile_lock import profile_storage_lock

logger = logging.getLogger(__name__)
_USER_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# 模块级锁：MemoryService 在 main.py / graph/store.py / what_changed.py 等处
# 各自实例化但共享同一 data/memory 目录，锁必须跨实例生效。
_PROFILE_LOCK = threading.RLock()


def _reject_non_finite_json(value: str) -> None:
    raise ValueError(f"non-finite JSON value: {value}")


class WatchlistLimitExceeded(Exception):
    def __init__(self, *, limit: int, current: int) -> None:
        super().__init__("watchlist limit exceeded")
        self.limit = limit
        self.current = current


def atomic_write_json(path: str, payload: Any) -> None:
    """原子写 JSON 到 path：唯一临时文件 + flush + fsync + os.replace。

    与 update_user_profile 内部的写法同源；抽出来是因为这里（如测试夹具）
    也需要按同一把锁、同一条 os.replace 路径落盘，否则直写目标文件会与持锁
    的写入方撞成 Windows 上的 PermissionError（Errno 13）。
    调用方负责持 _PROFILE_LOCK。
    """
    file_path = str(path)
    directory = os.path.dirname(file_path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=os.path.basename(file_path) + ".",
        suffix=".tmp",
        dir=directory,
        text=True,
    )
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(payload, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                logger.warning('[MemoryService] Failed to remove profile temp file')


def reset_profiles(directory: str, files: Dict[str, Any]) -> None:
    """按 user_id → payload 重置若干 profile 文件，持模块级锁并走原子替换。

    供测试夹具使用：绕开这一路径直写目标文件，会和并发持锁的写入方争抢同一
    个句柄（Windows 上表现为 Errno 13），也会留下读到半个文件的窗口。
    """
    with _PROFILE_LOCK, profile_storage_lock(directory):
        for user_id, payload in files.items():
            atomic_write_json(os.path.join(directory, f"{user_id}.json"), payload)


@dataclass
class UserProfile:
    """用户画像"""
    user_id: str
    risk_tolerance: str = "medium"  # low, medium, high
    investment_style: str = "balanced"  # conservative, balanced, aggressive
    watchlist: List[str] = field(default_factory=list)
    # Watchlist 2.0 — 每个 ticker 的额外元信息 (name / tags / note).
    # 保留 watchlist: List[str] 用于向后兼容; meta 单独存储,旧调用方无感知。
    watchlist_meta: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    preferences: Dict[str, Any] = field(default_factory=dict)
    last_active: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "risk_tolerance": self.risk_tolerance,
            "investment_style": self.investment_style,
            "watchlist": self.watchlist,
            "watchlist_meta": self.watchlist_meta,
            "preferences": self.preferences,
            "last_active": self.last_active
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'UserProfile':
        meta = data.get("watchlist_meta") or {}
        return cls(
            user_id=data.get("user_id", "default"),
            risk_tolerance=data.get("risk_tolerance", "medium"),
            investment_style=data.get("investment_style", "balanced"),
            watchlist=data.get("watchlist", []),
            watchlist_meta=meta if isinstance(meta, dict) else {},
            preferences=data.get("preferences", {}),
            last_active=data.get("last_active", datetime.now().isoformat())
        )

class MemoryService:
    """
    记忆服务
    目前使用简单的 JSON 文件存储，后续可迁移至 Redis/Postgres
    """

    def __init__(self, storage_path: Optional[str] = None):
        # 统一存储路径解析：未显式传参时遵循 MEMORY_STORAGE_PATH 环境变量，
        # 与 backend/graph/store.py 的解析保持一致，避免多实例各写各目录造成数据分裂。
        resolved = str(storage_path or os.getenv("MEMORY_STORAGE_PATH", "data/memory"))
        self.storage_path = resolved
        if not os.path.exists(resolved):
            os.makedirs(resolved)

    def _normalize_user_id(self, user_id: str) -> str:
        normalized = str(user_id or "").strip()
        if not _USER_ID_PATTERN.fullmatch(normalized):
            raise ValueError("invalid user_id: only [A-Za-z0-9._-], length 1-64")
        return normalized

    def _get_file_path(self, user_id: str) -> str:
        normalized_user_id = self._normalize_user_id(user_id)
        return os.path.join(self.storage_path, f"{normalized_user_id}.json")

    def get_user_profile(self, user_id: str) -> UserProfile:
        """获取用户画像，不存在则创建默认"""
        normalized_user_id = self._normalize_user_id(user_id)
        file_path = self._get_file_path(normalized_user_id)
        with _PROFILE_LOCK, profile_storage_lock(self.storage_path):
            if os.path.exists(file_path):
                try:
                    with open(file_path, 'r', encoding='utf-8') as f:
                        data = json_load_strict(f)
                    if not isinstance(data, dict):
                        raise ValueError("profile payload must be a JSON object")
                    stored_user_id = str(data.get("user_id") or normalized_user_id).strip()
                    if stored_user_id != normalized_user_id:
                        raise ValueError("profile user_id does not match its storage key")
                    watchlist = data.get("watchlist", [])
                    if not isinstance(watchlist, list) or any(
                        not isinstance(ticker, str) for ticker in watchlist
                    ):
                        raise ValueError("profile watchlist must be a list of strings")
                    if not isinstance(data.get("watchlist_meta", {}), dict):
                        raise ValueError("profile watchlist_meta must be an object")
                    if not isinstance(data.get("preferences", {}), dict):
                        raise ValueError("profile preferences must be an object")
                    data["user_id"] = normalized_user_id
                    return UserProfile.from_dict(data)
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError) as e:
                    backup_path = f"{file_path}.{uuid4().hex}.corrupt"
                    os.replace(file_path, backup_path)
                    logger.warning(
                        "[MemoryService] Corrupt profile moved to backup (%s)",
                        type(e).__name__,
                    )
                    return UserProfile(user_id=normalized_user_id)
            else:
                return UserProfile(user_id=normalized_user_id)

    def update_user_profile(self, profile: UserProfile) -> bool:
        """更新用户画像"""
        file_path = self._get_file_path(profile.user_id)
        profile.last_active = datetime.now().isoformat()
        tmp_path: Optional[str] = None
        try:
            with _PROFILE_LOCK, profile_storage_lock(self.storage_path):
                # 原子写：mkstemp 唯一临时文件 + fsync + os.replace，
                # 与 entitlements/config_router 等持久化模块的金标准保持一致。
                fd, tmp_path = tempfile.mkstemp(
                    prefix=os.path.basename(file_path) + ".",
                    suffix=".tmp",
                    dir=os.path.dirname(file_path) or ".",
                    text=True,
                )
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8') as f:
                        json.dump(
                            profile.to_dict(),
                            f,
                            indent=2,
                            ensure_ascii=False,
                            allow_nan=False,
                        )
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp_path, file_path)
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            logger.warning('[MemoryService] Failed to remove profile temp file')
            return True
        except Exception as e:
            logger.warning(
                "[MemoryService] Error saving profile (%s)",
                type(e).__name__,
            )
            return False

    def add_to_watchlist(
        self,
        user_id: str,
        ticker: str,
        *,
        name: Optional[str] = None,
        tags: Optional[List[str]] = None,
        note: Optional[str] = None,
        group: Optional[str] = None,
        priority: Optional[int] = None,
        watch_reason: Optional[str] = None,
        research_status: Optional[str] = None,
        max_watchlist: Optional[int] = None,
    ) -> bool:
        """添加关注。可选 name/tags/note/group/priority/watch_reason 元信息会写入 watchlist_meta。"""
        clean_ticker = str(ticker or "").strip().upper()
        if not clean_ticker:
            return False
        with _PROFILE_LOCK, profile_storage_lock(self.storage_path):
            profile = self.get_user_profile(user_id)
            ticker_key = next(
                (item for item in profile.watchlist if item.strip().upper() == clean_ticker),
                clean_ticker,
            )
            if ticker_key not in profile.watchlist:
                if max_watchlist is not None and max_watchlist >= 0 and len(profile.watchlist) >= max_watchlist:
                    raise WatchlistLimitExceeded(
                        limit=max_watchlist,
                        current=len(profile.watchlist),
                    )
                profile.watchlist.append(clean_ticker)
            # merge metadata (None values do not overwrite existing fields)
            existing = profile.watchlist_meta.get(
                ticker_key, profile.watchlist_meta.get(ticker_key.strip(), profile.watchlist_meta.get(clean_ticker, {}))
            ) if isinstance(profile.watchlist_meta, dict) else {}
            # 毒条目值（present-None/str）会让 dict(existing) 抛 TypeError/
            # ValueError——毒化后连 API 修复路径都被堵死；归 {} 让 merge 照常
            if not isinstance(existing, dict):
                existing = {}
            merged = dict(existing)
            if name is not None:
                merged["name"] = str(name).strip()
            if tags is not None:
                merged["tags"] = [str(t).strip() for t in tags if str(t).strip()]
            if note is not None:
                merged["note"] = str(note)
            if group is not None:
                merged["group"] = str(group).strip()
            if priority is not None:
                merged["priority"] = safe_int(priority, 0) or 0
            if watch_reason is not None:
                merged["watch_reason"] = str(watch_reason).strip()
            if research_status is not None:
                merged["research_status"] = str(research_status).strip()
            if "added_at" not in merged:
                merged["added_at"] = datetime.now().isoformat()
            merged["updated_at"] = datetime.now().isoformat()
            profile.watchlist_meta[ticker_key] = merged
            return self.update_user_profile(profile)

    def update_watchlist_meta(
        self,
        user_id: str,
        ticker: str,
        *,
        name: Optional[str] = None,
        tags: Optional[List[str]] = None,
        note: Optional[str] = None,
        group: Optional[str] = None,
        priority: Optional[int] = None,
        watch_reason: Optional[str] = None,
        research_status: Optional[str] = None,
    ) -> bool:
        """更新一个已存在的 watchlist 条目的元信息。ticker 必须已在列表中。"""
        clean_ticker = str(ticker or "").strip().upper()
        with _PROFILE_LOCK, profile_storage_lock(self.storage_path):
            profile = self.get_user_profile(user_id)
            if not any(item.strip().upper() == clean_ticker for item in profile.watchlist):
                return False
            if not self.add_to_watchlist(
                user_id,
                clean_ticker,
                name=name,
                tags=tags,
                note=note,
                group=group,
                priority=priority,
                watch_reason=watch_reason,
                research_status=research_status,
            ):
                raise OSError("Failed to persist watchlist metadata")
            return True

    def remove_from_watchlist(self, user_id: str, ticker: str) -> bool:
        """取消关注"""
        clean_ticker = str(ticker or "").strip().upper()
        with _PROFILE_LOCK, profile_storage_lock(self.storage_path):
            profile = self.get_user_profile(user_id)
            # 画像接口可保存旧格式，删除时清理同一代码的所有大小写、空格与重复记录。
            remaining = [
                item for item in profile.watchlist
                if item.strip().upper() != clean_ticker
            ]
            removed = len(remaining) != len(profile.watchlist)
            profile.watchlist = remaining
            if isinstance(profile.watchlist_meta, dict):
                for variant in list(profile.watchlist_meta):
                    if variant.strip().upper() == clean_ticker:
                        profile.watchlist_meta.pop(variant)
                        removed = True
            if removed:
                return self.update_user_profile(profile)
            return True

    def list_watchlist_items(self, user_id: str) -> List[Dict[str, Any]]:
        """返回 watchlist 数组,每项包含 ticker + meta。前端管理页用。"""
        profile = self.get_user_profile(user_id)
        meta = profile.watchlist_meta if isinstance(profile.watchlist_meta, dict) else {}
        items: List[Dict[str, Any]] = []
        for ticker in profile.watchlist:
            ticker_key = str(ticker).strip()
            entry = meta.get(ticker, meta.get(ticker_key, {}))
            if not entry and ticker_key.upper() != ticker_key:
                entry = meta.get(ticker_key.upper(), {})
            # watchlist_meta 顶层校验只保证 dict、不验条目值——profile 保存 API
            # 可写入 {"AAPL": null}/{"AAPL": "oops"} 并落盘；entry.get 的
            # AttributeError 会让 /api/watchlist 恒 500 且顶层形状合法、
            # 不触发 .corrupt 备份（同 R107-R120 毒条目类，按条归 {}）
            if not isinstance(entry, dict):
                entry = {}
            # dict 条目内的非 str/非 list 值同样可落盘（profile 保存 API 不验
            # 值类型）：{"name":123} 让 /api/user/watchlist?q= 的 .lower()
            # AttributeError 恒500；{"tags":"oops"} 以 str 返回破坏数组约定。
            # 读侧归一：name 非 str 归 str，tags 非 list 归 [] 且元素归 str
            # （同 R107-R120 毒条目类，毒值更深一层）
            name = entry.get("name")
            if name is not None and not isinstance(name, str):
                name = str(name)
            tags = entry.get("tags")
            tags = [str(t) for t in tags] if isinstance(tags, list) else []
            items.append({
                "ticker": ticker_key,
                "name": name,
                "tags": tags,
                "note": entry.get("note"),
                "group": entry.get("group"),
                "priority": entry.get("priority"),
                "watch_reason": entry.get("watch_reason"),
                "research_status": entry.get("research_status") or "new",
                "added_at": entry.get("added_at"),
                "updated_at": entry.get("updated_at"),
            })
        return items

    def set_preference(self, user_id: str, key: str, value: Any) -> bool:
        """设置偏好"""
        with _PROFILE_LOCK, profile_storage_lock(self.storage_path):
            profile = self.get_user_profile(user_id)
            profile.preferences[key] = value
            return self.update_user_profile(profile)
