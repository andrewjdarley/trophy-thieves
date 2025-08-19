import os
import json
import time
import threading
from datetime import datetime
from typing import Dict, List, Any, Optional, Set

import requests
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

API_KEY = os.getenv('BRAWLSTARS_API_KEY')
MY_ID = os.getenv('MY_ID')

if not API_KEY or not MY_ID:
	raise ValueError("Please set BRAWLSTARS_API_KEY and MY_ID in your .env file")

# Clean player id
MY_ID = MY_ID.strip('"\'')
if not MY_ID.startswith('#'):
	MY_ID = '#' + MY_ID

# Constants
BASE_URL = "https://api.brawlstars.com/v1"
HEADERS = {
	'Authorization': f'Bearer {API_KEY}',
	'Accept': 'application/json'
}

# Directory for outputs/state
BASE_DIR = os.path.join(os.getcwd(), 'trophyThieves')
os.makedirs(BASE_DIR, exist_ok=True)

# Files
QUEUE_FILE = os.path.join(BASE_DIR, 'queue.json')  # list of queued game items
RESULTS_FILE = os.path.join(BASE_DIR, 'results.jsonl')  # one game per line
PROCESSED_GAMES_FILE = os.path.join(BASE_DIR, 'processed_games.json')  # list of game_ids
PLAYER_CACHE_FILE = os.path.join(BASE_DIR, 'player_cache.json')  # tag -> profile
BATTLELOG_CACHE_FILE = os.path.join(BASE_DIR, 'battlelog_cache.json')  # tag -> {timestamp, games: [...]}
CHECKPOINT_META = os.path.join(BASE_DIR, 'checkpoint_meta.json')  # run metadata

# Rate limiting: 30 req/min = 2s between
class RateLimiter:
	def __init__(self, rpm: int = 30):
		self.delay = 60.0 / rpm
		self.last_request_time = 0.0
		self.lock = threading.Lock()

	def wait(self):
		with self.lock:
			now = time.time()
			elapsed = now - self.last_request_time
			if elapsed < self.delay:
				time.sleep(self.delay - elapsed)
			self.last_request_time = time.time()

rate_limiter = RateLimiter(30)

# State (in-memory)
queue: List[Dict[str, Any]] = []
processed_game_ids: Set[str] = set()
player_cache: Dict[str, Any] = {}
battlelog_cache: Dict[str, Any] = {}
queued_game_ids: Set[str] = set()  # to avoid dup enqueue within run

# Utilities

def safe_get(d: Dict[str, Any], *keys, default=None):
	val = d
	for k in keys:
		if isinstance(val, dict) and k in val:
			val = val[k]
		else:
			return default
	return val

def game_mode_is_trophy_thieves(mode: Optional[str]) -> bool:
	if not mode:
		return False
	mode_lower = mode.lower()
	return mode_lower in ('trophythieves', 'trophyrun')

def generate_game_id(item: Dict[str, Any]) -> str:
	battle_time = item.get('battleTime', '')
	event = item.get('event', {})
	event_id = str(event.get('id', ''))
	# Collect participant tags if available to strengthen uniqueness
	battle = item.get('battle', {})
	tags: List[str] = []
	for team in battle.get('teams', []) or []:
		for p in team or []:
			t = p.get('tag')
			if t:
				tags.append(t)
	tags.sort()
	participants_key = ','.join(tags)
	return f"{battle_time}_{event_id}_{participants_key}"

# Persistence

def load_json(path: str, default):
	if not os.path.exists(path):
		return default
	try:
		with open(path, 'r', encoding='utf-8') as f:
			return json.load(f)
	except Exception:
		return default

def save_json(path: str, data):
	with open(path, 'w', encoding='utf-8') as f:
		json.dump(data, f, indent=2, ensure_ascii=False)

# API helpers

def make_get(url: str, context: str):
	rate_limiter.wait()
	try:
		resp = requests.get(url, headers=HEADERS)
		if resp.status_code == 429:
			# Backoff on 429
			retry_after = int(resp.headers.get('retry-after', '60'))
			print(f"429 in {context}. Sleeping {retry_after}s...")
			time.sleep(retry_after)
			return make_get(url, context)
		resp.raise_for_status()
		return resp.json()
	except requests.exceptions.RequestException as e:
		print(f"Request error in {context}: {e}")
		return None


def fetch_battle_log(player_tag: str) -> Optional[Dict[str, Any]]:
	# Cache first
	cached = battlelog_cache.get(player_tag)
	if cached and isinstance(cached, dict) and 'items' in cached:
		return cached

	clean = player_tag.replace('#', '')
	url = f"{BASE_URL}/players/%23{clean}/battlelog"
	data = make_get(url, f"battlelog {player_tag}")
	if data and isinstance(data, dict) and 'items' in data:
		# Keep only recent items, but store full per API
		battlelog_cache[player_tag] = data
		return data
	return None


def fetch_player_profile(player_tag: str) -> Optional[Dict[str, Any]]:
	if player_tag in player_cache:
		return player_cache[player_tag]
	clean = player_tag.replace('#', '')
	url = f"{BASE_URL}/players/%23{clean}"
	data = make_get(url, f"profile {player_tag}")
	if data:
		player_cache[player_tag] = data
	return data

# Queue management

def enqueue_game(item: Dict[str, Any]):
	gid = generate_game_id(item)
	if gid in processed_game_ids or gid in queued_game_ids:
		return
	queue.append(item)
	queued_game_ids.add(gid)


def seed_queue_with_player(player_tag: str):
	log = fetch_battle_log(player_tag)
	if not log:
		return
	for item in log.get('items', []):
		mode = safe_get(item, 'event', 'mode') or safe_get(item, 'battle', 'mode')
		if game_mode_is_trophy_thieves(mode):
			enqueue_game(item)

# Processing

def process_game_item(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
	battle = item.get('battle', {})
	event = item.get('event', {})
	teams = battle.get('teams', []) or []

	# Build structured game
	game_id = generate_game_id(item)
	result = {
		'game_id': game_id,
		'battle_time': item.get('battleTime'),
		'event': {
			'id': event.get('id'),
			'mode': event.get('mode'),
			'map': event.get('map')
		},
		'battle': {
			'mode': battle.get('mode'),
			'type': battle.get('type'),
			'result': battle.get('result'),
			'duration': battle.get('duration'),
			'trophy_change': battle.get('trophyChange')
		},
		'teams': []
	}

	# Enrich players and collect opponent tags for recursion
	opponent_tags: Set[str] = set()
	for team_index, team in enumerate(teams):
		team_out = {
			'team_number': team_index + 1,
			'players': []
		}
		for player_index, p in enumerate(team or []):
			tag = p.get('tag')
			player_entry = {
				'position': player_index + 1,
				'name': p.get('name'),
				'tag': tag,
				'brawler': p.get('brawler', {})
			}
			# Fetch profile (cached)
			if tag:
				prof = fetch_player_profile(tag)
				if prof:
					player_entry['profile'] = {
						'name': prof.get('name'),
						'trophies': prof.get('trophies'),
						'highest_trophies': prof.get('highestTrophies'),
						'exp_level': prof.get('expLevel'),
						'exp_points': prof.get('expPoints'),
						'3vs3_victories': prof.get('3vs3Victories'),
						'solo_victories': prof.get('soloVictories'),
						'duo_victories': prof.get('duoVictories'),
						'club': prof.get('club'),
						'name_color': prof.get('nameColor'),
						'icon_id': safe_get(prof, 'icon', 'id')
					}
				# Mark for recursion
				opponent_tags.add(tag)
			team_out['players'].append(player_entry)
		result['teams'].append(team_out)

	# Recursively enqueue trophyThieves games from all opponents' battle logs
	for otag in opponent_tags:
		olog = fetch_battle_log(otag)
		if not olog:
			continue
		for oitem in olog.get('items', []):
			mode = safe_get(oitem, 'event', 'mode') or safe_get(oitem, 'battle', 'mode')
			if game_mode_is_trophy_thieves(mode):
				enqueue_game(oitem)

	return result

# Results persistence

def append_result(game_obj: Dict[str, Any]):
	# Append to JSONL
	with open(RESULTS_FILE, 'a', encoding='utf-8') as f:
		f.write(json.dumps(game_obj, ensure_ascii=False))
		f.write('\n')

# Checkpointing

def save_checkpoint():
	# Queue
	save_json(QUEUE_FILE, queue)
	# Processed
	save_json(PROCESSED_GAMES_FILE, sorted(list(processed_game_ids)))
	# Player cache
	save_json(PLAYER_CACHE_FILE, player_cache)
	# Battlelog cache (keep as-is)
	save_json(BATTLELOG_CACHE_FILE, battlelog_cache)
	# Meta
	meta = {
		'timestamp': datetime.now().isoformat(),
			'queue_size': len(queue),
			'processed_games_total': len(processed_game_ids)
	}
	save_json(CHECKPOINT_META, meta)
	print(f"Checkpoint saved. Queue: {meta['queue_size']}, Processed total: {meta['processed_games_total']}")


def load_checkpoint():
	global queue, processed_game_ids, player_cache, battlelog_cache, queued_game_ids
	queue = load_json(QUEUE_FILE, [])
	processed_game_ids = set(load_json(PROCESSED_GAMES_FILE, []))
	player_cache = load_json(PLAYER_CACHE_FILE, {})
	battlelog_cache = load_json(BATTLELOG_CACHE_FILE, {})
	# Rebuild queued_game_ids from current queue
	queued_game_ids = set(generate_game_id(it) for it in queue)

# Main

def run(max_games_to_process: int = 25):
	print("=== TrophyThieves Recursive Crawler ===")
	print(f"Seed player: {MY_ID}")
	print("Rate limit: 30 requests/minute")
	print(f"Output dir: {BASE_DIR}")
	print()

	# Load previous state if exists
	load_checkpoint()

	# If queue empty, seed with your trophyThieves games
	if not queue:
		print("Seeding queue from your recent battles...")
		seed_queue_with_player(MY_ID)
		print(f"Seeded {len(queue)} games into queue")
		save_checkpoint()

	processed_this_run = 0
	start_time = time.time()

	while queue and processed_this_run < max_games_to_process:
		item = queue.pop(0)
		gid = generate_game_id(item)
		if gid in processed_game_ids:
			continue

		mode = safe_get(item, 'event', 'mode') or safe_get(item, 'battle', 'mode')
		if not game_mode_is_trophy_thieves(mode):
			continue

		print(f"Processing game {processed_this_run + 1}/{max_games_to_process}: {gid}")
		game_obj = process_game_item(item)
		if game_obj is None:
			print("  Skipped (failed to process)")
			continue

		append_result(game_obj)
		processed_game_ids.add(gid)
		processed_this_run += 1

		# Periodic checkpoint every 5 games
		if processed_this_run % 5 == 0:
			print("Intermediate checkpoint...")
			save_checkpoint()

	# Final checkpoint
	save_checkpoint()
	duration = time.time() - start_time
	print()
	print(f"Run complete. Processed {processed_this_run} game(s) in {duration:.1f}s")
	print(f"Remaining queue: {len(queue)} (saved)")


if __name__ == '__main__':
	run(10000)  # Process 100 games per run 