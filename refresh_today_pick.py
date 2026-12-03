"""Refresh the small Today Pick shortlist from PORO.GG's public Korean pages."""

import argparse
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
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
MIN_MATCHES = 50
MAX_POSITION_PLAY_RANK = 35
KST = timezone(timedelta(hours=9))


def fetch(url):
    request = Request(url, headers={'User-Agent': BOT + '/1.0'})
    with urlopen(request, timeout=20) as response:
        return response.read().decode('utf-8')


def robots_for(origin):
    parser = RobotFileParser()
    try:
        parser.parse(fetch(origin + '/robots.txt').splitlines())
    except HTTPError as error:
        if error.code != 404:
            raise
        parser.parse([])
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


def counter_picks(rows, role, opponent, champion, names_by_id, popular):
    opponent_id = int(champion['key'])
    candidates = {}
    for row in rows:
        candidate_id = row['vsChampionId']
        if row['championId'] != opponent_id or row['positionId'] != POSITION_IDS[role]:
            continue
        if (candidate_id == opponent_id or candidate_id not in names_by_id
                or (POSITION_IDS[role], candidate_id) not in popular):
            continue
        games, opponent_wins = row['plays'], row['wins']
        if games >= MIN_MATCHES and 0 <= opponent_wins < games / 2:
            # Pull small samples toward 50% before ranking the candidate's win rate.
            candidates[names_by_id[candidate_id]] = ((games - opponent_wins + 10) / (games + 20), games)
    if len(candidates) < 2:
        raise ValueError(f'PORO.GG returned fewer than two counters with sufficient games: {opponent}/{role}')
    ranked = sorted(candidates, key=lambda name: (candidates[name], name), reverse=True)
    return sorted(ranked[:2])


def candidate_set(data):
    return (data['realmPatch'],
            {role: set(row['champions']) for role, row in data['positions'].items()},
            {(row['position'], row['opponent']): set(row['champions']) for row in data['matchups']})


def refresh(current):
    realm = json.loads(fetch(CDN + '/realms/kr.json'))
    version = realm['v']
    major, minor, _ = map(int, version.split('.'))
    realm_patch = f'{major}.{minor}'
    patch = f'{major + 10}.{minor}'
    patch_id = 100 * major + minor
    champions = json.loads(fetch(f'{CDN}/cdn/{version}/data/ko_KR/champion.json'))['data']
    by_name = {champion_key(champ['name']): champ for champ in champions.values()}
    names_by_id = {int(champ['key']): champ['name'] for champ in champions.values()}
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
    popular = {(row['positionId'], row['championId']) for row in tier_rows
               if 1 <= row['playRank'] <= MAX_POSITION_PLAY_RANK}

    matchups = []
    stats_by_champion = {}
    for pair in current['matchups']:
        role, opponent = pair['position'], pair['opponent']
        champion = by_name[champion_key(opponent)]
        slug = champion['id'].lower()
        url = f'{BASE}/champions/{slug}/sr/{LANES[role]}?{QUERY}'
        if not robots.can_fetch(BOT, url):
            raise ValueError(f'PORO.GG robots.txt disallows {url}')
        if slug not in stats_by_champion:
            stats_url = f'{STATS}/api/v1/champion-stats/counters/kr/{RANKED_QUEUES}/{slug}?{stats_query}'
            if not stats_robots.can_fetch(BOT, stats_url):
                raise ValueError(f'PORO.GG stats robots.txt disallows {stats_url}')
            time.sleep(2)
            payload = json.loads(fetch(stats_url))
            stats_by_champion[slug] = checked_stats(payload['championCounter'], patch_id)
        candidates = counter_picks(stats_by_champion[slug], role, opponent, champion, names_by_id, popular)
        matchups.append({'position': role, 'opponent': opponent, 'champions': candidates, 'source': url})
        print(f'{LANE_LABELS[role]} {opponent}: {", ".join(candidates)}', flush=True)

    return {**current, 'patch': patch, 'realmPatch': realm_patch,
            'reviewedAt': datetime.now(KST).date().isoformat(), 'sourceName': 'PORO.GG',
            'counterMetric': f'플래티넘+ 맞라인 승률 · {MIN_MATCHES}경기 이상',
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
