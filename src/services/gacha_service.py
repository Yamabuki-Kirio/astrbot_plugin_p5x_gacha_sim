"""抽卡服务：把「读状态 → 抽 → 写状态 + 历史」包成一个原子操作，并负责文案。

AstrBot 侧只调用这里的函数，不直接碰数据库和随机数。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta

from ..core.mechanics import GachaMechanics, PullResult
from ..core.models import Banner, PityState, Item
from ..core.collection import collectible, OwnedItem
from ..core.registry import Registry
from ..core.store import Store


@dataclass(frozen=True)
class DailyQuota:
    day: str
    used: int
    bonus: int
    signed: bool
    base: int

    @property
    def remaining(self):
        return max(0, self.base + self.bonus - self.used)


@dataclass
class DrawOutcome:
    banner: Banner
    results: list[PullResult]
    state: PityState
    cost: int
    elapsed_ms: int
    remaining: int = 0
    overflow_bonus: int = 0
    bonus_weapons: list[PullResult] = field(default_factory=list)

    @property
    def five_stars(self) -> list[PullResult]:
        return [r for r in self.results if r.rarity == 5]

    @property
    def four_stars(self) -> list[PullResult]:
        return [r for r in self.results if r.rarity == 4]

    def display_results(self) -> tuple[list[PullResult], list[PullResult]]:
        """把同步附赠的 5★ 武器融入多连结果卡面（替换同行低星填充位），返回 (用于出图的列表, 未能放入卡面的附赠武器)。"""
        display = list(self.results)
        unrendered: list[PullResult] = []
        if not self.bonus_weapons:
            return display, unrendered
        if len(display) <= 1:
            return display, list(self.bonus_weapons)
        for bonus in self.bonus_weapons:
            row_start = ((max(1, bonus.index) - 1) // 10) * 10
            row_end = min(len(display), row_start + 10)
            slot = next((i for i in range(row_end - 1, row_start - 1, -1) if display[i].rarity <= 3), None)
            if slot is None:
                slot = next((i for i in range(len(display) - 1, -1, -1) if display[i].rarity <= 3), None)
            if slot is not None:
                display[slot] = bonus
            else:
                unrendered.append(bonus)
        return display, unrendered

    def row_overflow_bonuses(
        self,
        display: list[PullResult] | None = None,
        unrendered: list[PullResult] | None = None,
    ) -> list[int]:
        """按每 10 抽一排汇总各排触发的满阶重复返还抽数（与出图卡片位置保持一致）。"""
        if display is None or unrendered is None:
            display, unrendered = self.display_results()
        pages = (len(display) + 9) // 10
        if pages <= 0:
            return []
        per_row = [0] * pages
        for slot_idx, result in enumerate(display):
            if result.overflow_bonus > 0:
                per_row[slot_idx // 10] += result.overflow_bonus
        for bonus in unrendered:
            if bonus.overflow_bonus > 0:
                row_idx = min(pages - 1, max(0, (max(1, bonus.index) - 1) // 10))
                per_row[row_idx] += bonus.overflow_bonus
        return per_row


MAX_DRAW_ALL_PULLS = 100
OVERFLOW_BONUS_BY_RARITY: dict[int, int] = {5: 10, 4: 1}


def overflow_bonus_for(item: Item) -> int:
    """满阶（已达 6/6）重复获得时返还的抽数：5★ 返还 10 抽，4★ 返还 1 抽。"""
    return OVERFLOW_BONUS_BY_RARITY.get(item.rarity, 0)


class GachaService:
    def __init__(self, registry: Registry, store: Store, record_history: bool = True,
                 daily_pulls: int = 10, signin_bonus: int = 10, clock=None):
        self.registry = registry
        self.store = store
        self.record_history = record_history
        if isinstance(daily_pulls, bool) or not isinstance(daily_pulls, int) or daily_pulls < 0:
            raise ValueError("每日基础抽数必须是非负整数")
        if isinstance(signin_bonus, bool) or not isinstance(signin_bonus, int) or signin_bonus < 0:
            raise ValueError("签到奖励抽数必须是非负整数")
        self.daily_pulls = daily_pulls
        self.signin_bonus = signin_bonus
        self.clock = clock or time.time
        self.mechanics = GachaMechanics()
        # 抽卡是「读改写」，串行化避免同一用户并发抽卡时保底计数丢失
        self._lock = threading.Lock()
        self.store.bootstrap_collection(self.registry.items)

    # ------------------------------------------------------------------
    def draw(self, platform_id: str, user_id: str, banner: Banner, count: int) -> DrawOutcome:
        if isinstance(count, bool) or not isinstance(count, int) or count not in (1, 10, 20, 30, 40, 50):
            raise ValueError("只支持单抽、十连、二十连、三十连、四十连或五十连")
        return self._draw(platform_id, user_id, banner, count)

    def draw_all(self, platform_id, user_id, banner, max_pulls: int = MAX_DRAW_ALL_PULLS):
        """消耗全部剩余额度，并自动顺延抽取途中触发满阶返还的抽数（单次上限默认 100 抽防死循环）。"""
        return self._draw(platform_id, user_id, banner, None, max_pulls=max_pulls)

    def _draw(self, platform_id, user_id, banner, count, max_pulls: int = MAX_DRAW_ALL_PULLS):
        if not banner.enabled:
            raise ValueError(f"卡池「{banner.name}」已停用")
        started = time.perf_counter()
        chain_refunds = count is None
        with self._lock, self.store.transaction():
            quota = self.quota_of(platform_id, user_id)
            if chain_refunds:
                if quota.remaining == 0:
                    raise ValueError("今日剩余 0 抽；未签到可发送 /签到 领取奖励，已签到请等待北京时间零点刷新。")
                to_draw = min(quota.remaining, max(1, int(max_pulls)))
            else:
                if quota.remaining < count:
                    tip = "可发送 /签到 领取今日奖励。" if not quota.signed else "今日已签到，请在北京时间零点刷新后再来。"
                    raise ValueError(f"今日剩余 {quota.remaining} 抽，本次需要 {count} 抽。{tip}")
                to_draw = count

            state = self.store.load_state(platform_id, user_id, banner.pity_group)
            owned_rows = self.store.owned_items(platform_id, user_id)
            seen = {row['item_id'] for row in owned_rows}
            live_chars = {row['item_id'] for row in owned_rows if row['item_id'].startswith('char:')}
            live_copies = {row['item_id']: row['copies'] for row in owned_rows}
            pick_bonus = getattr(self.mechanics, "pick_bonus_weapon", None)

            all_results: list[PullResult] = []
            all_bonus_weapons: list[PullResult] = []
            total_drawn = 0
            total_overflow = 0
            remaining = quota.remaining

            while to_draw > 0:
                try:
                    batch_results, state = self.mechanics.pull_many(
                        banner, state, to_draw, owned_chars=set(live_chars), owned_copies=dict(live_copies)
                    )
                except TypeError:
                    batch_results, state = self.mechanics.pull_many(banner, state, to_draw)

                batch_bonuses: list[PullResult] = []
                for idx, result in enumerate(batch_results):
                    seq_index = total_drawn + result.index
                    is_new_char = (
                        collectible(result.item)
                        and result.item.id.startswith('char:')
                        and result.item.id not in seen
                    )
                    updated = replace(result, index=seq_index, is_new=True if is_new_char else result.is_new)
                    batch_results[idx] = updated
                    if is_new_char:
                        seen.add(result.item.id)

                    live_copies[result.item.id] = live_copies.get(result.item.id, 0) + 1
                    if result.item.id.startswith('char:'):
                        live_chars.add(result.item.id)
                    if callable(pick_bonus) and result.rarity == 5 and result.item.id.startswith('char:'):
                        bonus_item = pick_bonus(banner, live_chars, live_copies)
                        if bonus_item is not None:
                            is_new_wp = bonus_item.id not in seen
                            if is_new_wp:
                                seen.add(bonus_item.id)
                            live_copies[bonus_item.id] = live_copies.get(bonus_item.id, 0) + 1
                            batch_bonuses.append(
                                PullResult(
                                    item=bonus_item,
                                    rarity=5,
                                    is_up=False,
                                    index=seq_index,
                                    pity5_after=result.pity5_after,
                                    pity4_after=result.pity4_after,
                                    is_new=is_new_wp,
                                )
                            )

                batch_overflow = 0
                for group in (batch_results, batch_bonuses):
                    for idx, r in enumerate(group):
                        if self.store.add_owned(platform_id, user_id, r.item):
                            bonus = overflow_bonus_for(r.item)
                            if bonus:
                                group[idx] = replace(r, overflow_bonus=bonus)
                                batch_overflow += bonus
                total_drawn += to_draw
                total_overflow += batch_overflow
                remaining = remaining - to_draw + batch_overflow
                all_results.extend(batch_results)
                all_bonus_weapons.extend(batch_bonuses)

                if not chain_refunds or remaining <= 0 or total_drawn >= max_pulls:
                    break
                to_draw = min(remaining, max_pulls - total_drawn)

            all_granted = all_results + all_bonus_weapons
            self.store.save_state(platform_id, user_id, banner.pity_group, state)
            if self.record_history:
                self.store.add_history(
                    platform_id,
                    user_id,
                    banner.id,
                    [(r.item.id, r.item.name, r.rarity, r.is_up) for r in all_granted if collectible(r.item)],
                )
            self.store.save_daily(
                platform_id, user_id, quota.day, quota.used + total_drawn,
                quota.bonus + total_overflow, quota.signed,
            )
        return DrawOutcome(
            banner=banner,
            results=all_results,
            state=state,
            cost=banner.cost * total_drawn,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            remaining=remaining,
            overflow_bonus=total_overflow,
            bonus_weapons=all_bonus_weapons,
        )

    # ------------------------------------------------------------------
    def _day(self):
        return datetime.fromtimestamp(self.clock(), timezone(timedelta(hours=8))).date().isoformat()

    def quota_of(self, platform_id, user_id):
        row = self.store.daily_status(platform_id, user_id, self._day())
        return DailyQuota(row["day"], row["used"], row["bonus"], bool(row["signed"]), self.daily_pulls)

    def signin(self, platform_id, user_id):
        with self._lock, self.store.transaction():
            quota = self.quota_of(platform_id, user_id)
            if quota.signed:
                return quota, False
            self.store.save_daily(platform_id, user_id, quota.day, quota.used,
                                  quota.bonus + self.signin_bonus, True)
            return DailyQuota(quota.day, quota.used, quota.bonus + self.signin_bonus, True, self.daily_pulls), True

    def refresh_all(self):
        with self._lock, self.store.transaction():
            return self.store.refresh_daily_all(self._day(), 10, self.daily_pulls)

    def team_of(self, platform_id, user_id):
        owned = []
        for row in self.store.owned_items(platform_id, user_id):
            item = self.registry.item(row['item_id']) or Item(
                id=row['item_id'], name=row['item_name'], kind=row['kind'], rarity=row['rarity'])
            owned.append(OwnedItem(item, row['copies']))
        return tuple(owned)

    def state_of(self, platform_id: str, user_id: str, banner: Banner) -> PityState:
        return self.store.load_state(platform_id, user_id, banner.pity_group)

    def select_character(self, platform_id: str, user_id: str, banner: Banner, item_id: str) -> str:
        """常驻池 300 抽自选：满足抽数就发一个 5★ 并把计数清零。"""
        if not banner.selector_at:
            raise ValueError("该卡池没有自选机制")
        with self._lock, self.store.transaction():
            state = self.state_of(platform_id, user_id, banner)
            total = state.total_of(banner.id)
            if total < banner.selector_at:
                raise ValueError(f"还没有到 {banner.selector_at} 抽（当前 {total} 抽）")
            item = self.registry.item(item_id)
            if item is None or item.rarity != 5 or item not in banner.candidates(5):
                raise ValueError("只能从本卡池的 5★ 候选里选")
            if self.record_history:
                self.store.add_history(platform_id, user_id, banner.id, [(item.id, item.name, 5, False)])
            overflow = self.store.add_owned(platform_id, user_id, item)
            bonus = overflow_bonus_for(item) if overflow else 0
            self.store.save_state(
                platform_id, user_id, banner.pity_group, state.with_total(banner.id, total - banner.selector_at))
            if bonus:
                quota = self.quota_of(platform_id, user_id)
                self.store.save_daily(platform_id, user_id, quota.day, quota.used, quota.bonus + bonus, quota.signed)
            return item.name + (f"（满阶重复，返还{bonus}抽）" if bonus else "")

    # ------------------------------------------------------------------
    # 文案
    # ------------------------------------------------------------------
    @staticmethod
    def format_result_line(result: PullResult) -> str:
        parts = [result.item.stars, result.item.name]
        if result.item.element:
            parts.append(f"（{result.item.element}）")
        if result.is_up:
            parts.append(" · UP")
        return "".join(parts)

    @staticmethod
    def format_bonus_names(weapons: list[PullResult]) -> str:
        counts: dict[str, int] = {}
        for w in weapons:
            counts[w.item.name] = counts.get(w.item.name, 0) + 1
        return "、".join(f"{name} ×{n}" if n > 1 else name for name, n in counts.items())

    def format_ten(self, outcome: DrawOutcome) -> str:
        label = {1: "单抽", 10: "十连", 20: "二十连", 30: "三十连", 40: "四十连", 50: "五十连"}.get(len(outcome.results), f"{len(outcome.results)}抽")
        lines = [f"【{outcome.banner.name}】{label}结果"]
        for index, result in enumerate(outcome.results, 1):
            lines.append(f"{index:>2}. {self.format_result_line(result)}")
        if outcome.bonus_weapons:
            lines.append(f"🎁 出金同步附赠 5★ 武器：{self.format_bonus_names(outcome.bonus_weapons)}")
        lines.append(
            f"—— 5★ ×{len(outcome.five_stars)} · 4★ ×{len(outcome.four_stars)} · 消耗 {outcome.cost} 晶珀"
        )
        lines.append(self.format_pity_short(outcome.banner, outcome.state))
        if outcome.overflow_bonus:
            lines.append(f"满阶重复返还 {outcome.overflow_bonus} 抽，已加入今日额度")
        return "\n".join(lines)

    def format_single(self, outcome: DrawOutcome) -> str:
        result = outcome.results[0]
        bonus_lines = (
            [f"🎁 出金同步附赠 5★ 武器：{self.format_bonus_names(outcome.bonus_weapons)}"]
            if outcome.bonus_weapons else []
        )
        return "\n".join(
            [
                f"【{outcome.banner.name}】单抽结果",
                self.format_result_line(result),
                *bonus_lines,
                f"—— 消耗 {outcome.cost} 晶珀",
                self.format_pity_short(outcome.banner, outcome.state),
                *([f"满阶重复返还 {outcome.overflow_bonus} 抽，已加入今日额度"] if outcome.overflow_bonus else []),
            ]
        )

    @staticmethod
    def format_pity_short(banner: Banner, state: PityState) -> str:
        hard5 = banner.hard_pity.get(5, 80)
        hard4 = banner.hard_pity.get(4, 10)
        text = f"5★ 保底 {state.pity5}/{hard5}（还差 {hard5 - state.pity5} 抽） · 4★ {state.pity4}/{hard4}"
        if banner.has_off_rate(5):
            text += " · 大保底：" + ("已触发，下次 5★ 必为 UP" if state.guaranteed5 else "未触发")
        text += f" · 共享累计 {state.pulls} 抽"
        return text

    def format_pity(self, banner: Banner, state: PityState) -> str:
        hard5 = banner.hard_pity.get(5, 80)
        hard4 = banner.hard_pity.get(4, 10)
        lines = [
            f"【{banner.name}】保底状态",
            f"5★ 已垫 {state.pity5}/{hard5} 抽，最多再 {hard5 - state.pity5} 抽必出",
            f"4★ 已垫 {state.pity4}/{hard4} 抽，最多再 {hard4 - state.pity4} 抽必出 4★ 及以上",
        ]
        if banner.has_off_rate(5):
            rate = banner.up_rate.get(5, 0.5)
            if state.guaranteed5:
                lines.append("大保底：已触发，下一次 5★ 必定是当期 UP")
            else:
                lines.append(f"小保底：未触发，下一次 5★ 有 {rate:.0%} 概率是 UP，否则进入大保底")
            lines.append(f"最坏情况：{banner.max_pity_hint()} 抽必得 UP")
        else:
            lines.append("本卡池没有 UP，5★ 等概率随机")
        lines.append(f"共享累计 {state.pulls} 抽（同类限定池互通）")
        if state.guaranteed5 and not banner.rate_up.get(5):
            lines.append("已保存角色/武器 UP 大保底，切换指定目标后生效；本池五星不消耗该资格。")
        lines.append(f"本池累计 {state.total_of(banner.id)} 抽（跨期继承：{banner.pity_group}）")
        if banner.selector_at:
            total = state.total_of(banner.id)
            lines.append(f"常驻自选：{banner.selector_at} 抽可选一个 5★，当前 {total} 抽")
        return "\n".join(lines)

    def format_history(self, platform_id: str, user_id: str, banner: Banner | None, page: int, page_size: int = 10) -> str:
        banner_id = banner.id if banner else None
        total = self.store.count_history(platform_id, user_id, banner_id)
        if total == 0:
            return "还没有四、五星角色或武器的抽卡记录。"
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(max(1, page), pages)
        rows = self.store.history(platform_id, user_id, page_size, (page - 1) * page_size, banner_id)
        lines = [f"四五星角色/武器记录（{page}/{pages} 页，共 {total} 条）"]
        for row in rows:
            stamp = time.strftime("%m-%d %H:%M", time.localtime(row["created_at"]))
            stars = "★" * row["rarity"]
            up = " UP" if row["is_up"] else ""
            lines.append(f"{stamp}  {stars} {row['item_name']}{up}")
        summary = self.store.rarity_summary(platform_id, user_id, banner_id)
        if summary:
            detail = " · ".join(f"{r}★×{n}" for r, n in sorted(summary.items(), reverse=True))
            lines.append(f"已记录：{sum(summary.values())} 次四五星获得（{detail}）")
        return "\n".join(lines)
