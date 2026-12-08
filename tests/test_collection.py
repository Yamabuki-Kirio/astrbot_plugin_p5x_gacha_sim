"""Collection stages, filtered history, rewards, migrations and adjacent card grouping."""
import sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from src.core.registry import Registry
from src.core.models import PityState,Item
from src.core.mechanics import PullResult
from src.core.store import Store
from src.core.collection import collectible,OwnedItem
from src.services.gacha_service import DrawOutcome, GachaService
from src.render.team import (team_rows,team_pages,render_team,_progress_icon,
                             _element_icons)
from src.render.renderer import Renderer

class FixedResults:
    def __init__(self,items):self.items=items
    def pull_many(self,banner,state,count):
        items=[self.items[n%len(self.items)] for n in range(count)]
        return [PullResult(i,i.rarity,False,n+1,0,0) for n,i in enumerate(items)], replace(
            state,pulls=state.pulls+count,totals={**state.totals,banner.id:state.total_of(banner.id)+count})

@pytest.fixture
def env(tmp_path):
    r=Registry.load(); store=Store(tmp_path/'team.db'); service=GachaService(r,store)
    yield r,store,service
    store.close()

@pytest.mark.parametrize('prefix,rarity',[('char:',4),('char:',5),('weapon:',4),('weapon:',5)])
def test_first_seven_copies_and_only_excess_reward(env,prefix,rarity):
    r,store,s=env; item=next(i for i in r.items.values() if i.id.startswith(prefix) and i.rarity==rarity)
    s.mechanics=FixedResults([item]); banner=r.banner('char_all_limited')
    for n in range(7):
        result=s.draw('qq','u',banner,1)
        assert result.results[0].is_new == (prefix == 'char:' and n == 0)
        owned=s.team_of('qq','u')
        assert len(owned)==1 and owned[0].copies==n+1 and owned[0].level==n
        assert owned[0].maxed==(n==6)
        assert result.overflow_bonus==0 and result.remaining==9-n
    result=s.draw('qq','u',banner,1)
    assert result.overflow_bonus==10 and result.remaining==12
    assert s.team_of('qq','u')[0].copies==7 and s.team_of('qq','u')[0].level==6
    result=s.draw('qq','u',banner,1)
    assert result.overflow_bonus==10 and result.remaining==21
    assert store.total_pulls('qq','u')==9 and store.count_history('qq','u')==9


def test_new_character_is_per_user_and_only_once_per_batch(env):
    registry, _, service = env
    item = next(item for item in registry.items.values() if item.id.startswith('char:') and collectible(item))
    service.mechanics = FixedResults([item])
    service.record_history = False
    banner = registry.banner('char_all_limited')
    for user_id in ('first', 'second'):
        result = service.draw('qq', user_id, banner, 10)
        assert [pull.is_new for pull in result.results] == [True] + [False] * 9

@pytest.mark.parametrize('initial,expected',[(0,30),(6,90),(7,100)])
def test_ten_pull_cap_crossing_and_refund_count(env,initial,expected):
    r,store,s=env; item=r.item('char:KOTONE'); s.mechanics=FixedResults([item])
    for _ in range(initial):store.add_owned('qq','u',item)
    out=s.draw('qq','u',r.banner('char_all_limited'),10)
    assert out.overflow_bonus==expected and out.remaining==expected
    assert s.team_of('qq','u')[0].copies==7
    assert s.quota_of('qq','u').used==10
    assert store.total_pulls('qq','u')==10


def test_only_high_star_characters_and_weapons_persist(env):
    r,store,s=env
    items=[r.item('char:KOTONE'), next(i for i in r.items.values() if i.id.startswith('weapon:') and i.rarity==4),
           next(i for i in r.items.values() if i.id.startswith('persona:')), Item('persona:fake5','高星人格面具','persona',5),
           Item('weapon:low','低星武器','weapon',3)]
    s.mechanics=FixedResults(items)
    s.draw('qq','u',r.banner('char_all_limited'),10)
    assert {e.item.id for e in s.team_of('qq','u')}=={items[0].id,items[1].id}
    assert all(e.copies==2 for e in s.team_of('qq','u'))
    with store._lock:
        raw=store._conn.execute('SELECT * FROM pull_history').fetchall()
    assert len(raw)==4 and all(row['rarity'] in (4,5) and row['item_id'].startswith(('char:','weapon:')) for row in raw)
    assert store.total_pulls('qq','u')==10


def test_collection_and_rewards_work_with_history_disabled(env):
    r,store,s=env; s.record_history=False; item=r.item('char:KOTONE')
    s.mechanics=FixedResults([item]); out=s.draw('qq','u',r.banner('char_all_limited'),10)
    assert out.remaining==30 and s.team_of('qq','u')[0].level==6
    assert store.count_history('qq','u')==0


def test_owner_variants_and_item_rarities_have_separate_levels(env):
    r,store,s=env
    items=[r.item('char:BERRY'),r.item('char:BERRY·Summer'),r.item('weapon:BERRY-weapon5-1'),r.item('weapon:BERRY-weapon4-1')]
    assert all(items)
    for n,item in enumerate(items):
        for _ in range(n+1):store.add_owned('qq','u',item)
    assert {e.item.id:e.level for e in s.team_of('qq','u')}=={i.id:n for n,i in enumerate(items)}
    assert s.team_of('other','u')==() and s.team_of('qq','other')==()


def test_failed_save_rolls_back_owned_and_overflow_reward(env,monkeypatch):
    r,store,s=env; item=r.item('char:KOTONE'); s.mechanics=FixedResults([item])
    for _ in range(6):store.add_owned('qq','u',item)
    before=s.team_of('qq','u'); original=store.save_daily
    def fail(*a,**kw):
        original(*a,**kw)
        raise RuntimeError('quota failure')
    monkeypatch.setattr(store,'save_daily',fail)
    with pytest.raises(RuntimeError):s.draw('qq','u',r.banner('char_all_limited'),10)
    assert s.team_of('qq','u')==before
    assert s.quota_of('qq','u').remaining==10
    assert store.total_pulls('qq','u')==0 and store.count_history('qq','u')==0


def test_new_day_keeps_collection_but_expires_overflow_credit(env):
    r,store,s=env; clock=[1794052799]; s.clock=lambda:clock[0]
    item=r.item('char:KOTONE'); s.mechanics=FixedResults([item])
    s.draw('qq','u',r.banner('char_all_limited'),10)
    assert s.quota_of('qq','u').remaining==30
    clock[0]+=86400
    assert s.quota_of('qq','u').remaining==10
    assert s.team_of('qq','u')[0].level==6
    assert s.draw('qq','u',r.banner('char_all_limited'),1).remaining==19


def test_import_old_histories_is_idempotent_and_never_backpays(tmp_path):
    r=Registry.load(); path=tmp_path/'legacy.db'; store=Store(path)
    char=r.item('char:KOTONE'); weapon=r.item('weapon:KOTONE-weapon5-1')
    store.add_history('qq','u','old',[(char.id,char.name,5,False)]*9+[(weapon.id,weapon.name,5,False)]*2+
                      [('persona:old','人格面具',3,False),('char:unknown','未知角色',5,False)])
    s=GachaService(r,store,record_history=False)
    owned={e.item.id:e.copies for e in s.team_of('qq','u')}
    assert owned=={char.id:7,weapon.id:2}
    assert s.quota_of('qq','u').remaining==10
    store.close(); store=Store(path)
    try:
        s=GachaService(r,store)
        assert {e.item.id:e.copies for e in s.team_of('qq','u')}==owned
        assert s.quota_of('qq','u').remaining==10
        s.mechanics=FixedResults([char])
        assert s.draw('qq','u',r.banner('char_all_limited'),1).overflow_bonus==10
    finally:store.close()


def test_same_item_across_service_connections_has_no_lost_copies_or_rewards(env):
    r,store,s=env; item=r.item('char:KOTONE'); s.mechanics=FixedResults([item])
    other=Store(store.path)
    try:
        second=GachaService(r,other); second.mechanics=FixedResults([item])
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(lambda service:service.draw('qq','u',r.banner('char_all_limited'),1),[s,second]))
        assert s.team_of('qq','u')[0].copies==2
        assert s.quota_of('qq','u').remaining==8
        for _ in range(5):store.add_owned('qq','u',item)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(lambda service:service.draw('qq','u',r.banner('char_all_limited'),1),[s,second]))
        assert sum(out.overflow_bonus for out in outcomes)==20
        assert s.quota_of('qq','u').remaining==26
        assert s.team_of('qq','u')[0].copies==7
    finally:other.close()


def test_team_grouping_attaches_best_weapon_to_character_cards(env):
    r,_,_=env
    entries=tuple(OwnedItem(i,7 if n%3==0 else 1) for n,i in enumerate(r.items.values()) if collectible(i))
    rows=team_rows(entries); pages=team_pages(entries)
    chars=[e for e in entries if e.item.id.startswith('char:')]
    slots=[s for row in rows for s in row]
    assert {s.item.id for s in slots}=={e.item.id for e in chars}
    assert len(slots)==len(chars)
    assert all(s.item.id.startswith('char:') for s in slots)
    weapons_by_owner={}
    for e in entries:
        if e.item.id.startswith('weapon:'):
            prev=weapons_by_owner.get(e.owner)
            if prev is None or (e.item.rarity,e.copies,e.item.id)>(prev.item.rarity,prev.copies,prev.item.id):
                weapons_by_owner[e.owner]=e
    for slot in slots:
        assert slot.weapon==weapons_by_owner.get(slot.owner)
    assert all(len(row)<=6 for row in rows) and all(len(page)<=4 for page in pages)
    assert tuple(row for page in pages for row in page)==rows


def test_combined_pool_grants_sync_bonus_weapon_for_owned_characters(env):
    r,store,s=env
    banner=r.banner('all_limited')
    assert any(i.id.startswith('char:') for i in banner.candidates(5))
    assert any(i.id.startswith('weapon:') for i in banner.candidates(5))
    aigis=r.item('char:AEGIS')
    store.add_owned('qq','u',aigis)
    from src.core.mechanics import GachaMechanics
    class FirstFiveThenLow:
        def __init__(self): self.calls=0
        def random(self):
            self.calls+=1
            return 0.0 if self.calls==1 else 0.99
        def choice(self,seq): return seq[0]
    s.mechanics=GachaMechanics(FirstFiveThenLow())
    out=s.draw('qq','u',banner,10)
    assert len(out.results)==10 and s.quota_of('qq','u').used==10
    assert out.results[0].rarity==5 and out.results[0].item.id.startswith('char:')
    assert len(out.bonus_weapons)==1
    bonus=out.bonus_weapons[0]
    assert bonus.rarity==5 and bonus.item.id.startswith('weapon:')
    # 同步附赠的 5★ 武器优先来自玩家已拥有角色（包含本次新抽到的角色或原本拥有的 AEGIS）
    owned_owners={aigis.id, out.results[0].item.id}
    from src.core.collection import owner_id
    assert owner_id(bonus.item) in owned_owners
    # 同步武器已入队并可融入十连结果展示（不增卡槽数）
    owned_ids={e.item.id for e in s.team_of('qq','u')}
    assert bonus.item.id in owned_ids
    display,unrendered=out.display_results()
    assert len(display)==10 and not unrendered
    assert any(x.item.id==bonus.item.id for x in display)


def test_team_render_max_effect_and_empty_collection(env):
    r,_,_=env; renderer=Renderer(); item=r.item('char:KOTONE')
    normal=render_team(renderer,team_pages([OwnedItem(item,1)])[0],r,'测试用户',1,1,1,0,10)
    maxed=render_team(renderer,team_pages([OwnedItem(item,7)])[0],r,'测试用户',1,1,1,0,10)
    assert normal.size==maxed.size==(1920,1306)
    assert normal.tobytes()!=maxed.tobytes()
    empty=render_team(renderer,(),r,'空收藏',1,1,0,0,10)
    assert empty.size==(1920,1306)


def test_team_uses_distinct_element_and_progress_assets(env):
    r,_,_=env; renderer=Renderer()
    aigis=r.item('char:AEGIS'); crow=r.item('char:CROW')
    assert _element_icons(renderer,aigis)[0].tobytes()!=_element_icons(renderer,crow)[0].tobytes()
    weapon=next(i for i in r.items.values() if i.id.startswith('weapon:AEGIS-weapon'))
    assert _progress_icon(renderer,OwnedItem(aigis,7)).tobytes()!=_progress_icon(renderer,OwnedItem(weapon,7)).tobytes()


def test_selector_acquisition_enters_collection_without_spending_draws(env):
    r,store,s=env; banner=r.banner('char_standard'); item=banner.candidates(5)[0]
    store.save_state('qq','u',banner.pity_group,PityState(pulls=300,totals={banner.id:300}))
    assert s.select_character('qq','u',banner,item.id)==item.name
    assert s.team_of('qq','u')[0].level==0
    assert s.quota_of('qq','u').remaining==10 and store.total_pulls('qq','u')==300


def test_clear_user_removes_collection(env):
    r,store,s=env; store.add_owned('qq','u',r.item('char:KOTONE'))
    store.clear_user('qq','u')
    assert s.team_of('qq','u')==()


def test_overflow_signin_refresh_stack_and_reward_is_not_a_draw(env):
    r,store,s=env; item=r.item('char:KOTONE'); s.mechanics=FixedResults([item])
    result=s.draw('qq','u',r.banner('char_all_limited'),10)
    assert result.remaining==30
    assert s.signin('qq','u')[0].remaining==40
    assert s.refresh_all()==1 and s.quota_of('qq','u').remaining==50
    assert store.total_pulls('qq','u')==10 and s.quota_of('qq','u').used==10


def test_insufficient_quota_does_not_anticipate_duplicate_refunds(env):
    r,store,s=env; s.daily_pulls=0; item=r.item('char:KOTONE')
    for _ in range(7):store.add_owned('qq','u',item)
    s.mechanics=FixedResults([item])
    with pytest.raises(ValueError):s.draw('qq','u',r.banner('char_all_limited'),1)
    assert s.team_of('qq','u')[0].copies==7 and s.quota_of('qq','u').remaining==0
    assert store.total_pulls('qq','u')==0


@pytest.mark.parametrize('count',[20,30,40,50])
def test_bulk_duplicates_cap_and_refund_across_rows(env,count):
    r,store,s=env
    s.daily_pulls=count
    item=r.item('char:KOTONE')
    s.mechanics=FixedResults([item])
    result=s.draw('qq','u',r.banner('char_all_limited'),count)
    assert result.overflow_bonus==(count-7)*10
    assert result.remaining==(count-7)*10
    assert s.team_of('qq','u')[0].level==6
    assert store.total_pulls('qq','u')==count
    assert store.count_history('qq','u')==count


def test_display_results_preserves_pull_order_and_places_bonus_adjacent(env):
    r,_,_=env
    banner=r.banner('all_limited')
    five_char=next(i for i in banner.candidates(5) if i.id.startswith('char:'))
    four_item=banner.candidates(4)[0]
    low_item=banner.candidates(2)[0]
    bonus_weapon=next(i for i in banner.candidates(5) if i.id.startswith('weapon:'))
    state=PityState()

    def _pull(item,idx,rarity=None):
        return PullResult(item=item,rarity=rarity or item.rarity,is_up=False,index=idx,pity5_after=0,pity4_after=0)

    # Case 1: 5★ char at pull #1, 4★ at pull #6 -> bonus placed at slot 1 right next to pull #1
    res1=[_pull(low_item,i+1) for i in range(10)]
    res1[0]=_pull(five_char,1)
    res1[5]=_pull(four_item,6)
    out1=DrawOutcome(banner=banner,results=res1,state=state,cost=1500,elapsed_ms=1,
                     bonus_weapons=[_pull(bonus_weapon,1,rarity=5)])
    disp1,unrendered1=out1.display_results()
    assert not unrendered1
    assert disp1[0].item.id==five_char.id
    assert disp1[1].item.id==bonus_weapon.id
    assert disp1[5].item.id==four_item.id

    # Case 2: 5★ char at pull #10 -> bonus placed at slot 8 adjacent to pull #10
    res2=[_pull(low_item,i+1) for i in range(10)]
    res2[9]=_pull(five_char,10)
    out2=DrawOutcome(banner=banner,results=res2,state=state,cost=1500,elapsed_ms=1,
                     bonus_weapons=[_pull(bonus_weapon,10,rarity=5)])
    disp2,unrendered2=out2.display_results()
    assert not unrendered2
    assert disp2[9].item.id==five_char.id
    assert disp2[8].item.id==bonus_weapon.id

    # Case 3: 5★ char at pull #5, 4★ at pull #6 -> skips 4★ at slot 5 and places bonus at slot 3
    res3=[_pull(low_item,i+1) for i in range(10)]
    res3[4]=_pull(five_char,5)
    res3[5]=_pull(four_item,6)
    out3=DrawOutcome(banner=banner,results=res3,state=state,cost=1500,elapsed_ms=1,
                     bonus_weapons=[_pull(bonus_weapon,5,rarity=5)])
    disp3,unrendered3=out3.display_results()
    assert not unrendered3
    assert disp3[4].item.id==five_char.id
    assert disp3[5].item.id==four_item.id
    assert disp3[3].item.id==bonus_weapon.id
