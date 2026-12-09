"""Refresh the small Today Pick shortlist from PORO.GG's public Korean pages."""

import argparse
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup


BASE = 'https://poro.gg'
STATS = 'https://lol.dakgg.io'
CDN = 'https://ddragon.leagueoflegends.com'
BOT = 'LunchLoL-PatchPicks'
QUERY = urlencode({'hl': 'ko-KR', 'region': 'KR'})
LANES = {'T': 'top', 'J': 'jng', 'M': 'mid', 'B': 'adc', 'S': 'sup'}
POSITION_IDS = {'T': 1, 'J': 2, 'M': 3, 'B': 4, 'S': 5}
LANE_LABELS = {'T': '탑', 'J': '정글', 'M': '미드', 'B': '원딜', 'S': '서폿'}
RANKED_QUEUES = 420440
PLATINUM_PLUS = 3
RELIABLE_MATCHES = 50
BROAD_MIN_WIN_RATE = 48
SAMPLED_PLAY_RANK = 8
HOUSE_OPPONENTS = {
    'T': ('세트', '잭스'),
    'J': ('나피리', '워윅'),
    'M': ('럭스', '아칼리'),
    'B': ('미스 포츈', '애쉬'),
    'S': ('럭스', '세라핀'),
}
KST = timezone(timedelta(hours=9))


def fetch(url, *, allow_missing=False):
    request = Request(url, headers={'User-Agent': BOT + '/1.0'})
    try:
        with urlopen(request, timeout=20) as response:
            return response.read().decode('utf-8')
    except (OSError, HTTPException, UnicodeDecodeError) as error:
        if isinstance(error, HTTPError):
            if allow_missing and error.code == 404:
                return ''
            final_url = error.geturl()
            if final_url and final_url != url:
                url = f'{url} (redirected to {final_url})'
        raise OSError(f'GET {url}: {error}') from error


def robots_for(origin):
    parser = RobotFileParser()
    parser.parse(fetch(origin + '/robots.txt', allow_missing=True).splitlines())
    return parser


def text(tag):
    return ' '.join(tag.stripped_strings) if tag else ''


def champion_key(name):
    return ''.join(name.split())


def patch_picks(page, patch, source):
    heading = next((tag for tag in page.find_all('h3') if text(tag) == f'v{patch} 소환사의 협곡 티어'), None)
    if heading is None or not any(text(button) == 'KR' for button in page.find_all('button')):
        raise ValueError('PORO.GG home does not show the expected KR patch')
    picks = {}
    for lane_panel in heading.find_next_sibling('div').find_all('section', recursive=False):
        links = lane_panel.select('a[aria-label][href]')
        if not links:
            continue
        lane_path = links[0]['href'].rstrip('/').rsplit('/', 1)[-1]
        role = next((role for role, lane in LANES.items() if lane == lane_path), None)
        if role is None:
            continue
        names = dict.fromkeys(link['aria-label'] for link in links
                              if link['href'].rstrip('/').endswith('/sr/' + lane_path))
        if len(names) < 4 or role in picks:
            raise ValueError(f'PORO.GG returned incomplete or duplicate tier rows for {role}')
        picks[role] = {'champions': sorted(list(names)[:4]), 'source': source}
    if set(picks) != set(LANES):
        raise ValueError(f'PORO.GG tier roles did not match: {list(picks)}')
    return {role: picks[role] for role in LANES}


def checked_stats(data, patch_id):
    if (data['shard'], data['patch'], data['queueId'], data['tierId']) != (
        'kr', patch_id, RANKED_QUEUES, PLATINUM_PLUS
    ):
        raise ValueError('PORO.GG stats metadata did not match the KR ranked patch')
    return data['stats']


def matchup_shortlists(rows, champions_by_id):
    by_position = {position: role for role, position in POSITION_IDS.items()}
    candidates = {}
    for row in rows:
        position, champion_id, opponent_id = row['positionId'], row['championId'], row['vsChampionId']
        if (position not in by_position or champion_id not in champions_by_id or champion_id == opponent_id
                or opponent_id not in champions_by_id):
            continue
        games, wins = row['plays'], row['wins']
        if games > 0 and 0 <= wins <= games:
            # Each source payload includes both directions of the matchup.
            candidates.setdefault((position, champion_id), {})[opponent_id] = (games - wins, games)

    matchups = []
    for (position, champion_id), threats in sorted(candidates.items()):
        role = by_position[position]
        champion = champions_by_id[champion_id]
        # Pull small samples toward 50% when ranking candidates.
        ranked = sorted((cid for cid, (wins, games) in threats.items() if wins * 2 > games), key=lambda cid: (
            threats[cid][1] >= RELIABLE_MATCHES,
            (threats[cid][0] + 10) / (threats[cid][1] + 20), threats[cid][1], cid
        ), reverse=True)
        selected = {champions_by_id[cid]['name']: threats[cid] for cid in ranked[:3]}
        broad = {champions_by_id[cid]['name']: (wins, games)
                 for cid, (wins, games) in sorted(threats.items())
                 if games >= RELIABLE_MATCHES and wins * 100 >= BROAD_MIN_WIN_RATE * games}
        if not selected and not broad:
            continue
        names = sorted(selected)
        matchups.append({
            'position': role,
            'opponent': champion['name'],
            'champions': names,
            'source': f"{BASE}/champions/{champion['id'].lower()}/sr/{LANES[role]}?{QUERY}",
            'stats': {name: {'wins': wins, 'games': games} for name, (wins, games) in {**broad, **selected}.items()},
        })
    return matchups


def candidate_set(data):
    return (data['realmPatch'],
            {role: set(row['champions']) for role, row in data['positions'].items()},
            {(row['position'], row['opponent']): (set(row['champions']), set(row.get('stats', {})))
             for row in data['matchups']},
            set(data.get('champions', [])))


def refresh(current):
    realm = json.loads(fetch(CDN + '/realms/kr.json'))
    version = realm['v']
    major, minor, _ = map(int, version.split('.'))
    realm_patch = f'{major}.{minor}'
    patch = f'{major + 10}.{minor}'
    patch_id = 100 * major + minor
    champions = json.loads(fetch(f'{CDN}/cdn/{version}/data/ko_KR/champion.json'))['data']
    by_name = {champion_key(champ['name']): champ for champ in champions.values()}
    champions_by_id = {int(champ['key']): champ for champ in champions.values()}
    robots = robots_for(BASE)
    stats_robots = robots_for(STATS)
    home_url = f'{BASE}/?{QUERY}'
    if not robots.can_fetch(BOT, home_url):
        raise ValueError('PORO.GG robots.txt disallows the home page')
    positions = patch_picks(BeautifulSoup(fetch(home_url), 'html.parser'), patch, home_url)
    if any(champion_key(name) not in by_name for row in positions.values() for name in row['champions']):
        raise ValueError('PORO.GG tier list contains a name missing from Korean Data Dragon')

    stats_query = urlencode({'patch': patch_id, 'tierId': PLATINUM_PLUS})
    tier_url = f'{STATS}/api/v1/champion-stats/tiers/kr/{RANKED_QUEUES}?{stats_query}'
    if not stats_robots.can_fetch(BOT, tier_url):
        raise ValueError(f'PORO.GG stats robots.txt disallows {tier_url}')
    tier_rows = checked_stats(json.loads(fetch(tier_url))['championTier'], patch_id)
    seed_ids = {int(by_name[champion_key(name)]['key'])
                for names in HOUSE_OPPONENTS.values() for name in names}
    seed_ids.update(row['championId'] for row in tier_rows
                    if row['positionId'] in POSITION_IDS.values() and 1 <= row['playRank'] <= SAMPLED_PLAY_RANK)
    seed_ids.update(int(by_name[champion_key(name)]['key'])
                    for row in positions.values() for name in row['champions'])

    rows_by_matchup = {}
    for cid in sorted(seed_ids):
        slug = champions_by_id[cid]['id'].lower()
        stats_url = f'{STATS}/api/v1/champion-stats/counters/kr/{RANKED_QUEUES}/{slug}?{stats_query}'
        if not stats_robots.can_fetch(BOT, stats_url):
            raise ValueError(f'PORO.GG stats robots.txt disallows {stats_url}')
        time.sleep(1)
        payload = json.loads(fetch(stats_url))
        rows = checked_stats(payload['championCounter'], patch_id)
        for row in rows:
            key = (row['positionId'], row['championId'], row['vsChampionId'])
            if key not in rows_by_matchup or row['championId'] == cid:
                rows_by_matchup[key] = row

    matchups = matchup_shortlists(rows_by_matchup.values(), champions_by_id)
    matchups = [row for row in matchups if robots.can_fetch(BOT, row['source'])]
    counts = {role: sum(row['position'] == role and bool(row['champions']) for row in matchups)
              for role in LANES}
    if min(counts.values()) < 2:
        raise ValueError(f'PORO.GG has too few qualifying matchups for a position: {counts}')
    print(', '.join(f'{LANE_LABELS[role]} {count}' for role, count in counts.items()), flush=True)

    return {**current, 'patch': patch, 'realmPatch': realm_patch,
            'reviewedAt': datetime.now(KST).date().isoformat(), 'sourceName': 'PORO.GG',
            'opponentSelection': '한국어 챔피언 목록 전체',
            'counterMetric': '플래티넘+ 맞라인 승률', 'reliableMatches': RELIABLE_MATCHES,
            'broadMinWinRate': BROAD_MIN_WIN_RATE,
            'champions': sorted(champ['name'] for champ in champions.values()),
            'positions': positions, 'matchups': matchups}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Validate the live source without writing JSON.')
    args = parser.parse_args()
    target = Path(__file__).resolve().with_name('today-pick-meta.json')
    try:
        current = json.loads(target.read_text(encoding='utf-8'))
        updated = refresh(current)
        if candidate_set(current) == candidate_set(updated):
            print('Patch and candidate sets are unchanged.')
        elif args.check:
            print('Live candidate sets verified. No file written in check mode.')
        else:
            with tempfile.NamedTemporaryFile('w', dir=target.parent, encoding='utf-8', delete=False) as temp:
                name = temp.name
                json.dump(updated, temp, ensure_ascii=False, indent=2)
                temp.write('\n')
            os.replace(name, target)
            print('Updated today-pick-meta.json.')
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f'Refresh stopped; kept the current JSON: {error}\n')


if __name__ == '__main__':
    main()
