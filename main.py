"""AstrBot commands backed by the MeetYourMeta weapon-list API."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import AsyncGenerator
from urllib.request import Request, urlopen

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register


@register("astrbot_plugin_cod_meta", "Scetick", "COD各代配枪与梯队榜查询", "1.6.5")
class CodMetaPlugin(Star):
    CACHE_TTL_SECONDS = 6 * 60 * 60
    DEFAULT_VERSION = "cod23"
    VERSION_NAMES = {
        "22": "黑色行动7",
        "21": "黑色行动6", "20": "现代战争III",
        "19": "现代战争II", "bf6": "战地6",
        "bf6_redsec": "战地6 REDSEC",
        "cod23": "现代战争4", "wz3": "战区3",
        "dmz": "DMZ",
    }
    ALIASES = {
        "cod22": "22", "bo7": "22", "cod21": "21", "bo6": "21",
        "cod20": "20", "mwiii": "20", "mw3": "20",
        "cod19": "19", "mwii": "19", "mw2": "19", "战地6": "bf6",
        "战地": "bf6", "bf6": "bf6",
        "cod23": "cod23", "23": "cod23", "mw4": "cod23", "mwiv": "cod23",
        "wz": "wz3", "wz3": "wz3", "战区3": "wz3", "dmz": "dmz",
        "bf6_redsec": "bf6_redsec",
    }
    TIERS = {f"t{i}" for i in range(5)} | {"t0.5", "t1.5", "t2.5", "t3.5"}
    PARTS = {
        "muzzle": "枪口", "barrel": "枪管", "laser": "镭射", "optic": "瞄具",
        "stock": "枪托", "underbarrel": "下挂", "magazine": "弹匣",
        "rearGrip": "后握把", "comb": "枪梳", "stockPad": "枪托垫",
        "fireMods": "射击改装", "ammunition": "弹药", "bolt": "枪机",
        "guard": "护木", "trigger": "扳机", "apex": "超限改装",
    }
    API_URLS = {
        "22": "https://www.meetyourmeta.com/wzguides/v1/apis/bo7/gunsmith/weapon_list",
        "21": "https://www.meetyourmeta.com/wzguides/v1/apis/bo6_gunsmith/weapon_list",
        "20": "https://www.meetyourmeta.com/wzguides/v1/apis/mwiii_gunsmith/weapon_list",
        "19": "https://www.meetyourmeta.com/wzguides/v1/apis/mwii_gunsmith/list?page=1&size=1000",
        "bf6": "https://www.meetyourmeta.com/wzguides/v1/apis/bf6/gunsmith/weapon_list",
        "cod23": "https://www.meetyourmeta.com/wzguides/v1/apis/mw4/gunsmith/list?mode=MP&page=1&size=20&sort=rank",
        "wz3": "https://www.meetyourmeta.com/wzguides/v1/apis/mw4/gunsmith/list?mode=WZ&page=1&size=20&sort=rank",
        "dmz": "https://www.meetyourmeta.com/wzguides/v1/apis/mw4/gunsmith/list?mode=DMZ&page=1&size=20&sort=rank",
    }
    UNSUPPORTED = {"三角洲", "delta"}

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._cache: dict[str, dict] = {}
        self._cache_lock = asyncio.Lock()
        self._cache_dir = Path("data/plugin_data/astrbot_plugin_cod_meta")
        self._user_defaults: dict[str, str] | None = None
        self._user_defaults_lock = asyncio.Lock()
        self._user_gun_aliases: dict[str, dict[str, str]] | None = None
        self._user_gun_aliases_lock = asyncio.Lock()

    @classmethod
    def _version(cls, token: str) -> str | None:
        value = token.lower()
        if value in cls.VERSION_NAMES:
            return value
        return cls.ALIASES.get(value)

    @staticmethod
    def _user_scope_key(event: AstrMessageEvent) -> str | None:
        try:
            user_id = event.get_sender_id()
            group_id = event.get_group_id()
            platform = event.get_platform_name()
        except (AttributeError, TypeError):
            return None
        if user_id is None or str(user_id).strip() == "":
            return None
        user_id = str(user_id)
        platform = str(platform or "unknown")
        if group_id is not None and str(group_id).strip() != "":
            return f"{platform}:group:{group_id}:user:{user_id}"
        return f"{platform}:private:user:{user_id}"

    async def _load_user_defaults_locked(self) -> dict[str, str]:
        if self._user_defaults is not None:
            return self._user_defaults
        path = self._cache_dir / "user_defaults.json"
        try:
            raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
            parsed = json.loads(raw)
            values = parsed.get("preferences", {}) if isinstance(parsed, dict) else {}
            self._user_defaults = {
                str(key): str(version)
                for key, version in values.items()
                if isinstance(key, str) and version in self.VERSION_NAMES
            } if isinstance(values, dict) else {}
        except (OSError, ValueError, TypeError):
            self._user_defaults = {}
        return self._user_defaults

    async def _get_user_default(self, event: AstrMessageEvent) -> str | None:
        key = self._user_scope_key(event)
        if key is None:
            return None
        async with self._user_defaults_lock:
            preferences = await self._load_user_defaults_locked()
            return preferences.get(key)

    async def _save_user_defaults_locked(self) -> None:
        path = self._cache_dir / "user_defaults.json"
        await asyncio.to_thread(self._cache_dir.mkdir, parents=True, exist_ok=True)
        temp_path = path.with_suffix(".tmp")
        payload = {"preferences": self._user_defaults or {}}
        await asyncio.to_thread(
            temp_path.write_text,
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        await asyncio.to_thread(temp_path.replace, path)

    async def _set_user_default(self, event: AstrMessageEvent, version: str | None) -> bool:
        key = self._user_scope_key(event)
        if key is None:
            return False
        async with self._user_defaults_lock:
            preferences = await self._load_user_defaults_locked()
            if version is None:
                preferences.pop(key, None)
            else:
                preferences[key] = version
            await self._save_user_defaults_locked()
        return True

    async def _load_user_gun_aliases_locked(self) -> dict[str, dict[str, str]]:
        if self._user_gun_aliases is not None:
            return self._user_gun_aliases
        path = self._cache_dir / "user_gun_aliases.json"
        try:
            raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
            parsed = json.loads(raw)
            values = parsed.get("preferences", {}) if isinstance(parsed, dict) else {}
            self._user_gun_aliases = {
                str(scope): {
                    str(alias).casefold(): str(target)
                    for alias, target in aliases.items()
                    if isinstance(alias, str) and isinstance(target, str) and target.strip()
                }
                for scope, aliases in values.items()
                if isinstance(scope, str) and isinstance(aliases, dict)
            } if isinstance(values, dict) else {}
        except (OSError, ValueError, TypeError):
            self._user_gun_aliases = {}
        return self._user_gun_aliases

    async def _save_user_gun_aliases_locked(self) -> None:
        path = self._cache_dir / "user_gun_aliases.json"
        await asyncio.to_thread(self._cache_dir.mkdir, parents=True, exist_ok=True)
        temp_path = path.with_suffix(".tmp")
        payload = {"preferences": self._user_gun_aliases or {}}
        await asyncio.to_thread(
            temp_path.write_text,
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        await asyncio.to_thread(temp_path.replace, path)

    async def _get_user_gun_alias(self, event: AstrMessageEvent, name: str) -> str | None:
        scope = self._user_scope_key(event)
        if scope is None:
            return None
        async with self._user_gun_aliases_lock:
            aliases = await self._load_user_gun_aliases_locked()
            return aliases.get(scope, {}).get(name.strip().casefold())

    async def _set_user_gun_aliases(
        self, event: AstrMessageEvent, aliases: list[str], target: str
    ) -> bool:
        scope = self._user_scope_key(event)
        if scope is None:
            return False
        async with self._user_gun_aliases_lock:
            preferences = await self._load_user_gun_aliases_locked()
            user_aliases = preferences.setdefault(scope, {})
            for alias in aliases:
                user_aliases[alias.casefold()] = target.strip()
            await self._save_user_gun_aliases_locked()
        return True

    async def _list_user_gun_aliases(self, event: AstrMessageEvent) -> dict[str, str] | None:
        scope = self._user_scope_key(event)
        if scope is None:
            return None
        async with self._user_gun_aliases_lock:
            preferences = await self._load_user_gun_aliases_locked()
            return dict(preferences.get(scope, {}))

    async def _remove_user_gun_alias(
        self, event: AstrMessageEvent, alias: str | None = None
    ) -> bool:
        scope = self._user_scope_key(event)
        if scope is None:
            return False
        async with self._user_gun_aliases_lock:
            preferences = await self._load_user_gun_aliases_locked()
            if alias is None:
                preferences.pop(scope, None)
            else:
                preferences.get(scope, {}).pop(alias.casefold(), None)
            await self._save_user_gun_aliases_locked()
        return True

    @classmethod
    def _discover_api_url(cls, version: str, current_url: str, referer: str) -> str | None:
        """从官网前端 HTML/JS 资源中自动探测最新的 API 路径和参数，或回退无 season 参数。"""
        base_host = "https://www.meetyourmeta.com"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/132.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/javascript,*/*;q=0.8",
        }
        try:
            with urlopen(Request(referer, headers=headers), timeout=15) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
            scripts = re.findall(r'<script[^>]+src=["\']([^"\']+\.js[^"\']*)["\']', html)
            for src in scripts[:5]:
                js_url = src if src.startswith("http") else f"{base_host}/{src.lstrip('/')}"
                with urlopen(Request(js_url, headers=headers), timeout=15) as js_resp:
                    js_text = js_resp.read().decode("utf-8", errors="ignore")
                if version in {"cod23", "wz3", "dmz"}:
                    api_mode = {"cod23": "MP", "wz3": "WZ", "dmz": "DMZ"}[version]
                    match = re.search(r"(/wzguides/v\d+/apis/mw4/gunsmith/list)", js_text)
                    path = match.group(1) if match else "/wzguides/v1/apis/mw4/gunsmith/list"
                    return f"{base_host}{path}?mode={api_mode}&page=1&size=20&sort=rank"
        except Exception as exc:
            logger.debug("Auto-discover API URL from frontend JS skipped: %s", exc)
        stripped = re.sub(r"([?&])season=[^&]*&?", r"\1", current_url).rstrip("?&")
        return stripped if stripped != current_url else None

    async def _fetch(self, version: str, mode: str = "MULTIPLAY") -> dict:
        # MW4 列表接口改用 rank 排序参数，避免读取旧接口格式留下的缓存。
        if version in {"cod23", "wz3", "dmz"}:
            cache_key = f"{version}:api5"
        else:
            cache_key = f"{version}:{mode if version == 'bf6' else ''}"
        safe_key = cache_key.replace(":", "_")
        cache_path = self._cache_dir / f"{safe_key}.json"
        async with self._cache_lock:
            record = self._cache.get(cache_key)
            if record is None:
                try:
                    raw = await asyncio.to_thread(cache_path.read_text, encoding="utf-8")
                    candidate = json.loads(raw)
                    if isinstance(candidate.get("data"), dict):
                        record = candidate
                        self._cache[cache_key] = record
                except (OSError, ValueError, AttributeError):
                    record = None

            if record and time.time() - record.get("fetched_at", 0) < self.CACHE_TTL_SECONDS:
                return record["data"]

            url = self.API_URLS.get(version)
            if not url:
                raise ValueError(f"{self.VERSION_NAMES.get(version, version)} 的武器列表接口尚未配置。")
            if version == "bf6":
                url += f"?mode={mode}"

            if version in {"cod23", "wz3", "dmz"}:
                referer = {
                    "cod23": "https://www.meetyourmeta.com/mw4/loadouts",
                    "wz3": "https://www.meetyourmeta.com/mw4/loadouts",
                    "dmz": "https://www.meetyourmeta.com/mw4/loadouts?mode=WZ",
                }[version]
            elif version == "bf6":
                referer = "https://meetyourmeta.com/bf6/weapons"
            else:
                referer = "https://meetyourmeta.com/"

            def get_json(target_url: str) -> dict:
                request = Request(
                    target_url,
                    headers={
                        "Accept": "application/json, text/plain, */*",
                        "Accept-Language": "zh-CN,zh;q=0.9",
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/132.0.0.0 Safari/537.36"
                        ),
                        "Origin": "https://www.meetyourmeta.com",
                        "Referer": referer,
                    },
                )
                with urlopen(request, timeout=20) as response:
                    return json.loads(response.read().decode("utf-8"))

            def validate_result(res: dict) -> dict:
                if res.get("code") != "A00001" or not isinstance(res.get("data"), dict):
                    raise ValueError("站点 API 返回了无法识别的数据。")
                data_obj = res["data"]
                if version in {"19", "cod23", "wz3", "dmz"}:
                    if not isinstance(data_obj.get("list"), list) or not data_obj["list"]:
                        raise ValueError(f"{self.VERSION_NAMES[version]} API 响应中缺少有效的 data.list。")
                return data_obj

            try:
                try:
                    result = await asyncio.to_thread(get_json, url)
                    payload = validate_result(result)
                except Exception as first_err:
                    discovered_url = await asyncio.to_thread(
                        self._discover_api_url, version, url, referer
                    )
                    if not discovered_url or discovered_url == url:
                        raise first_err
                    logger.info("Retrying %s with auto-discovered API URL: %s", version, discovered_url)
                    result = await asyncio.to_thread(get_json, discovered_url)
                    payload = validate_result(result)
                    self.API_URLS[version] = discovered_url
                fresh = {"fetched_at": time.time(), "data": payload}
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                temp_path = cache_path.with_suffix(".tmp")
                await asyncio.to_thread(
                    temp_path.write_text,
                    json.dumps(fresh, ensure_ascii=False),
                    encoding="utf-8",
                )
                await asyncio.to_thread(temp_path.replace, cache_path)
                self._cache[cache_key] = fresh
                return payload
            except Exception:
                if record:
                    logger.warning("API refresh failed; using stale cache for %s", cache_key)
                    return record["data"]
                raise

    @staticmethod
    def _plain_name(value: str) -> str:
        return re.sub(r"<[^>]*>", "", value or "").strip()

    @classmethod
    def _attachment_count(cls, build: dict) -> int:
        return sum(
            1 for key in cls.PARTS
            if isinstance(build.get(key), dict) and build[key].get("name")
        )

    async def _tier_text(self, version: str, tier: str, mode: str = "MULTIPLAY") -> str:
        data = await self._fetch(version, mode)
        if tier.casefold() == "t0":
            ranked: dict[str, list[str]] = {}
            if version in {"19", "cod23", "wz3", "dmz"}:
                for item in data.get("list", []):
                    rank = str(item.get("rankStr") or "").casefold()
                    name = item.get("name")
                    if rank.startswith("t") and rank[1:].replace(".", "", 1).isdigit():
                        if float(rank[1:]) <= 1 and name:
                            if version == "dmz":
                                count = self._attachment_count(item)
                                name = f"{name}（{count}配件）"
                            ranked.setdefault(rank, []).append(name)
            else:
                for key, weapons in data.items():
                    rank = str(key).casefold()
                    if (rank.startswith("t") and rank[1:].replace(".", "", 1).isdigit()
                            and float(rank[1:]) <= 1 and isinstance(weapons, list)):
                        ranked[rank] = [weapon.get("name", "") for weapon in weapons
                                        if isinstance(weapon, dict) and weapon.get("name")]
            tiers = sorted(ranked, key=lambda item: float(item[1:]))
            tiers = [item for item in tiers if ranked[item]]
            if not tiers:
                raise ValueError(f"【{self.VERSION_NAMES[version]}】没有 T0 至 T1 梯队数据。")
            return (f"【{self.VERSION_NAMES[version]} · T0-T1 梯队榜】\n" + "\n".join(
                f"{item.upper()}：" + "、".join(dict.fromkeys(ranked[item])) for item in tiers
            ))
        if version in {"19", "cod23", "wz3", "dmz"}:
            builds = [build for build in data["list"]
                      if (build.get("rankStr") or "").casefold() == tier.casefold()]
            if not builds:
                raise ValueError(f"【{self.VERSION_NAMES[version]}】没有 {tier.upper()} 梯队数据。")
            names = []
            for build in builds:
                name = build.get("name", "")
                if version == "dmz" and name:
                    name = f"{name}（{self._attachment_count(build)}配件）"
                if name:
                    names.append(name)
            return f"【{self.VERSION_NAMES[version]} · {tier.upper()}】\n" + "、".join(
                dict.fromkeys(names))
        weapons = data.get(tier, [])
        if not weapons:
            raise ValueError(f"【{self.VERSION_NAMES[version]}】没有 {tier.upper()} 梯队数据。")
        names = [weapon.get("name", "") for weapon in weapons if weapon.get("name")]
        return f"【{self.VERSION_NAMES[version]} · {tier.upper()}】\n" + "、".join(names)

    async def _gun_text(self, version: str, name: str, mode: str = "MULTIPLAY") -> str:
        data = await self._fetch(version, mode)
        weapons = [weapon for key, values in data.items()
                   if isinstance(values, list) and key.lower().startswith("t")
                   for weapon in values if isinstance(weapon, dict)]
        weapons += [weapon for weapon in data.get("unranked", []) if isinstance(weapon, dict)]
        if version in {"19", "cod23", "wz3", "dmz"}:
            weapons += [build for build in data.get("list", []) if isinstance(build, dict)]
        weapon = next((item for item in weapons if name.casefold() in
                       (str(item.get("name") or "") + " " +
                        str(item.get("nameEng") or "")).casefold()), None)
        if not weapon:
            raise ValueError(f"在【{self.VERSION_NAMES[version]}】中没有找到枪械：{name}")
        if version in {"cod23", "wz3", "dmz"}:
            matching = [item for item in data.get("list", [])
                        if name.casefold() in (str(item.get("name") or "") + " " +
                                                str(item.get("nameEng") or "")).casefold()]
            return self._format_loadouts(version, matching)
        builds = weapon.get("gunsmithList") or []
        if not builds:
            raise ValueError(f"{weapon.get('name')} 暂无已收录的配装。")
        lines = [f"【{self.VERSION_NAMES[version]}】{weapon.get('name')} 配装"]
        for index, build in enumerate(builds, 1):
            title = self._plain_name(build.get("name", "")).strip()
            lines.append(f"\n方案{index}{': ' + title if title else ''}（{build.get('rangeStr', '')}）")
            for key, label in self.PARTS.items():
                part = build.get(key)
                if isinstance(part, dict) and part.get("name"):
                    suffix = "（可选）" if part.get("optional") is True else ""
                    lines.append(f"{label}：{part['name']}{suffix}")
            if build.get("code"):
                lines.append(f"配装码：{build['code']}")
            if build.get("comment"):
                lines.append(f"备注：{build['comment']}")
        return "\n".join(lines)

    def _format_loadouts(self, version: str, builds: list[dict]) -> str:
        if not builds:
            raise ValueError("没有找到匹配的配装记录。")
        weapon_name = builds[0].get("name", "未知武器")
        lines = [f"【{self.VERSION_NAMES[version]}】{weapon_name} 配装"]
        for index, build in enumerate(builds, 1):
            tier = build.get("rankStr")
            tier_text = f"{tier} · " if tier else ""
            attachment_text = (
                f"（{self._attachment_count(build)}配件）" if version == "dmz" else ""
            )
            lines.append(
                f"\n方案{index}：{tier_text}{build.get('rangeStr', '')}"
                f"{attachment_text}"
            )
            price = build.get("price")
            if version == "dmz" and price not in (None, ""):
                lines.append(f"价格：{price}")
            for key, label in self.PARTS.items():
                part = build.get(key)
                if isinstance(part, dict) and part.get("name"):
                    suffix = "（可选）" if part.get("optional") is True else ""
                    lines.append(f"{label}：{part['name']}{suffix}")
            if build.get("code"):
                lines.append(f"配装码：{build['code']}")
            if build.get("comment"):
                lines.append(f"备注：{build['comment']}")
        return "\n".join(lines)

    async def _handle(self, event: AstrMessageEvent, forced_version: str | None = None) -> AsyncGenerator[MessageChain, None]:
        args = event.message_str.strip().split()
        if args and args[0].lower().lstrip("/") in {
            "cod", "cod22", "cod21", "cod20", "cod19", "cod23",
            "bf6", "wz", "wz3", "dmz", "战地6",
        }:
            args = args[1:]
        if args and args[0].lower() in self.UNSUPPORTED:
            yield event.plain_result("该版本/模式目前尚未接入 MeetYourMeta API，暂不支持查询。")
            return
        personal_default = None
        if forced_version is None:
            personal_default = await self._get_user_default(event)
        version = (forced_version or personal_default or
                   str(self.config.get("default_version", self.DEFAULT_VERSION)))
        default_mode = "MULTIPLAY"
        if version == "bf6_redsec":
            version, default_mode = "bf6", "REDSEC"
        if forced_version is None and args and (mapped := self._version(args[0])):
            version = mapped
            args = args[1:]
            default_mode = "MULTIPLAY"
        mode = default_mode
        if version == "bf6" and args and args[0].lower() in {"redsec", "大逃杀", "吃鸡"}:
            mode = "REDSEC"
            args = args[1:]
        mode_label = "大逃杀" if mode == "REDSEC" else "本体"
        tier = args[0].lower() if args else "t0"
        try:
            if tier in self.TIERS:
                text = await self._tier_text(version, tier, mode)
                if version == "bf6":
                    text = text.replace("【战地6 ·", f"【战地6 {mode_label} ·", 1)
            elif tier in {"榜单", "总榜", "梯队", "强度榜"}:
                data = await self._fetch(version, mode)
                if version in {"19", "cod23", "wz3", "dmz"}:
                    by_tier: dict[str, list[str]] = {}
                    for item in data.get("list", []):
                        key = str(item.get("rankStr") or "").lower()
                        name = item.get("name")
                        if key and name:
                            if version == "dmz":
                                name = f"{name}（{self._attachment_count(item)}配件）"
                            by_tier.setdefault(key, []).append(name)
                    tier_keys = sorted(by_tier, key=lambda key: float(key[1:]))
                    rows = [f"{key.upper()}：" + "、".join(dict.fromkeys(by_tier[key]))
                            for key in tier_keys]
                else:
                    tier_keys = sorted((key for key, val in data.items()
                                        if re.fullmatch(r"t\d+(?:\.\d+)?", key) and isinstance(val, list)),
                                       key=lambda key: float(key[1:]))
                    rows = [f"{key.upper()}：" + "、".join(
                        item.get("name", "") for item in data[key] if item.get("name"))
                        for key in tier_keys]
                if not rows:
                    raise ValueError(f"【{self.VERSION_NAMES[version]}】没有可用的梯队数据。")
                text = f"【{self.VERSION_NAMES[version]} 梯队武器】\n" + "\n".join(rows)
            else:
                gun = " ".join(args)
                gun = await self._get_user_gun_alias(event, gun) or gun
                text = await self._gun_text(version, gun, mode)
            yield event.plain_result(f"{text}\n\n数据来源：MeetYourMeta")
        except ValueError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.exception("COD meta API query failed: %s", exc)
            yield event.plain_result(f"查询失败：API 请求异常（{type(exc).__name__}）。")

    @filter.command(
        "cod",
        alias={
            "cod19", "cod20", "cod21", "cod22", "cod23", "bf6", "wz3",
            "dmz", "wz", "战地6", "codhelp", "setcod", "setcodgun", "setcodname",
        },
    )
    async def cod(self, event: AstrMessageEvent) -> AsyncGenerator[MessageChain, None]:
        tokens = event.message_str.strip().split()
        command = tokens[0].lower().lstrip("/") if tokens else "cod"
        if command == "codhelp":
            async for result in self.codhelp(event):
                yield result
            return
        if command == "setcod":
            async for result in self.setcod(event):
                yield result
            return
        if command in {"setcodgun", "setcodname"}:
            async for result in self.setcodgun(event):
                yield result
            return

        forced_versions = {
            "cod19": "19", "cod20": "20", "cod21": "21", "cod22": "22",
            "cod23": "cod23", "bf6": "bf6", "战地6": "bf6",
            "wz": "wz3", "wz3": "wz3", "dmz": "dmz",
        }
        async for result in self._handle(event, forced_versions.get(command)):
            yield result

    async def codhelp(self, event: AstrMessageEvent) -> AsyncGenerator[MessageChain, None]:
        yield event.plain_result(
            "【COD 配枪查询帮助】\n"
            "查询格式：\n"
            "/cod 版本 梯队或枪名（例：/cod 23 t0、/cod dmz X-58夜神）\n"
            "/cod版本 梯队或枪名（例：/cod23 t0、/cod19 枪名）\n"
            "也可直接使用：/wz（战区/WZ）、/wz3、/dmz、/bf6；"
            "战地6大逃杀：/战地6 redsec t0\n"
            "不写版本时使用个人默认版本；/cod t0 会列出 T0 至 T1 梯队。\n"
            "设置个人默认：/setcod 版本；清除设置：/setcod reset\n"
            "设置枪械外号：/setcodname 外号 正式枪名（也可用 /setcodgun，多个外号用 / 分隔）；"
            "例：/setcodname .57 点57阿塔罗斯；/setcodname list 查看；"
            "/setcodname del 外号 删除；/setcodname reset 清空"
        )

    async def setcodgun(self, event: AstrMessageEvent) -> AsyncGenerator[MessageChain, None]:
        raw = event.message_str.strip()
        for prefix in ("/setcodgun", "setcodgun", "/setcodname", "setcodname"):
            if raw.lower().startswith(prefix):
                raw = raw[len(prefix):].strip()
                break

        if not raw:
            yield event.plain_result(
                "用法：/setcodname 外号 正式枪名（也可用 /setcodgun；"
                "例：/setcodname .57 点57阿塔罗斯）；"
                "多个外号用 / 分隔。/setcodname list 查看，/setcodname del 外号删除，"
                "/setcodname reset 清空。"
            )
            return

        action = raw.casefold()
        try:
            if action in {"list", "列表", "查看"}:
                aliases = await self._list_user_gun_aliases(event)
                if aliases is None:
                    yield event.plain_result("无法读取发送者 QQ 号，不能读取个人外号表。")
                elif not aliases:
                    yield event.plain_result("当前会话还没有设置枪械外号。")
                else:
                    rows = [f"{alias} → {target}" for alias, target in sorted(aliases.items())]
                    yield event.plain_result("【个人枪械外号】\n" + "\n".join(rows))
                return

            if action in {"reset", "重置", "清空", "清除"}:
                saved = await self._remove_user_gun_alias(event)
                yield event.plain_result(
                    "已清空当前会话的个人枪械外号。" if saved
                    else "无法读取发送者 QQ 号，未能清空个人外号表。"
                )
                return

            if action.startswith("del ") or action.startswith("删除 "):
                alias = raw.split(maxsplit=1)[1].strip()
                if not alias:
                    yield event.plain_result("请提供要删除的外号，例如：/setcodname del .57")
                    return
                saved = await self._remove_user_gun_alias(event, alias)
                yield event.plain_result(
                    f"已删除外号：{alias}" if saved else "无法读取发送者 QQ 号，未能删除外号。"
                )
                return

            if "=" in raw:
                alias_text, _, target = raw.partition("=")
            else:
                alias_text, separator, target = raw.partition(" ")
                if not separator:
                    target = ""
            alias_names = [item.strip() for item in alias_text.split("/") if item.strip()]
            target = target.strip()
            if not alias_names or not target:
                yield event.plain_result(
                    "格式不正确。请使用：/setcodname 外号 正式枪名，"
                    "例如 /setcodgun .57 点57阿塔罗斯。"
                )
                return
            saved = await self._set_user_gun_aliases(event, alias_names, target)
            if not saved:
                yield event.plain_result("无法读取发送者 QQ 号，未能保存个人枪械外号。")
                return
            yield event.plain_result(
                f"已设置枪械外号：{'、'.join(alias_names)} → {target}。"
            )
        except OSError:
            logger.exception("Failed to save personal COD gun aliases")
            yield event.plain_result("保存外号失败，请检查 AstrBot 数据目录的写入权限。")

    async def setcod(self, event: AstrMessageEvent) -> AsyncGenerator[MessageChain, None]:
        args = event.message_str.strip().split()
        if args and args[0].lower().lstrip("/") == "setcod":
            args = args[1:]
        if not args:
            yield event.plain_result(
                "用法：/setcod 版本（例如 /setcod dmz、/setcod 23、/setcod bf6 redsec）；"
                "使用 /setcod reset 清除当前会话的个人设置。"
            )
            return

        if args[0].lower() in {"reset", "重置", "清除"}:
            try:
                saved = await self._set_user_default(event, None)
            except OSError:
                logger.exception("Failed to clear personal COD default")
                yield event.plain_result("保存设置失败，请检查 AstrBot 数据目录的写入权限。")
                return
            if not saved:
                yield event.plain_result("无法读取发送者 QQ 号，未能清除个人默认版本。")
                return
            yield event.plain_result("已清除当前会话的个人默认版本，将使用插件全局默认设置。")
            return

        if len(args) == 2 and args[0].lower() == "bf6" and args[1].lower() in {
            "redsec", "大逃杀", "吃鸡",
        }:
            version = "bf6_redsec"
        elif len(args) == 1:
            version = self._version(args[0])
        else:
            version = None

        if version not in self.VERSION_NAMES:
            yield event.plain_result(
                "无法识别版本。可选：COD19、COD20、COD21、COD22、COD23、WZ、WZ3、DMZ、"
                "BF6（或 BF6 REDSEC）。"
            )
            return
        try:
            saved = await self._set_user_default(event, version)
        except OSError:
            logger.exception("Failed to save personal COD default")
            yield event.plain_result("保存设置失败，请检查 AstrBot 数据目录的写入权限。")
            return
        if not saved:
            yield event.plain_result("无法读取发送者 QQ 号，未能保存个人默认版本。")
            return
        scope = "当前群聊与本人" if event.get_group_id() else "当前 QQ 私聊"
        yield event.plain_result(
            f"已为{scope}设置默认版本：{self.VERSION_NAMES[version]}。"
        )
