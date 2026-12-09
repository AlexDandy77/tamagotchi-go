#!/usr/bin/env python3
"""Demo: push notifications in two packages, without Firebase.

Creates two new active packages, A and B, as the demo admin. Player 1 is enrolled in both, Player 2 only in B, and
each registers one push device per package. Then:
  - Player 2 sends Player 1 a friend request: a message to the user, pushed to all of Player 1's devices;
  - Player 1 invites Player 2 to a guild: pushed to Player 2's package-B device;
  - both fight a guild raid, Player 1 with its package-A pet and Player 2 with its package-B pet: each push about the
    raid goes only to the device of the package whose pet took part (`recipientPackages` in the event).
It reads Notification's push log lines, so it works with the default FCM_MODE=mock (no Firebase key needed), and
prints which device of which package got every push. For real browser windows use demo_firebase.py --two-packages.

    python scripts/lab.py up
    python scripts/demo_packages.py

Nothing secret is printed. The players, packages and guild it creates stay in the lab, like the smoke tests' data.
"""
import datetime
import json
import subprocess
import sys
import time
import uuid

from lab import ROOT, environment
from smoke import request, USERS
from smoke_live import GUILD, NOTIFICATIONS, PETS, RAIDS, REGISTRY, create_battle_package, eventually, key

failures = []


def check(name, ok):
    print(('  ✓ ' if ok else '  ✗ ') + name, flush=True)
    if not ok:
        failures.append(name)


def fcm_mode():
    return subprocess.run(['docker', 'compose', 'exec', '-T', 'notification', 'printenv', 'FCM_MODE'], cwd=ROOT,
                          capture_output=True, text=True).stdout.strip()


def pushes(since, devices):
    """(event type, device label, package ID) for every push the mock sender logged to one of our devices.
    devices maps the last 6 characters of each placeholder token (what the log shows) to its label."""
    out = subprocess.run(['docker', 'compose', 'logs', 'notification', '--since', since, '--no-log-prefix'],
                         cwd=ROOT, capture_output=True, text=True, encoding='utf-8', errors='replace').stdout
    seen = set()
    for line in out.splitlines():
        try:
            entry = json.loads(line[line.index('{'):])
        except ValueError:
            continue
        tail = str(entry.get('token', ''))[-6:]
        if entry.get('msg') == 'mock push' and tail in devices:
            seen.add((entry.get('type'), devices[tail], entry.get('packageId')))
    return seen


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    mode = fcm_mode()
    if mode != 'mock':
        raise SystemExit(f"Notification runs FCM_MODE={mode or '(unset or not running)'}: this demo registers "
                         'placeholder device tokens, which Firebase would refuse. Use FCM_MODE=mock, or '
                         'demo_firebase.py --two-packages with real browser windows.')
    password = environment()['SEED_PASSWORD']
    admin = request(USERS, 'POST', '/v1/auth/login', {'email': 'alice@demo.invalid', 'password': password})['accessToken']
    since = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    print('Creating package A and package B (admin)…', flush=True)
    packages = {'A': create_battle_package(admin), 'B': create_battle_package(admin)}
    label = {packages['A']: 'package A', packages['B']: 'package B'}
    players = {}
    for name, package in (('Player 1', packages['A']), ('Player 2', packages['B'])):
        username = 'pkgdemo_' + uuid.uuid4().hex[:12]
        session = request(USERS, 'POST', '/v1/auth/register', {'username': username, 'email': username + '@demo.invalid',
                          'password': password, 'packageId': package}, key=key(), expected=201)
        players[name] = {'token': session['accessToken'], 'id': session['user']['id']}
    p1, p2 = players['Player 1'], players['Player 2']
    request(USERS, 'PUT', f"/v1/users/me/packages/{packages['B']}", token=p1['token'], key=key())
    rosters = {name: eventually(lambda t=p['token']: request(PETS, 'GET', '/v1/pets', token=t),
                                lambda r, n=need: len(r['pets']) >= n, f'{name} starters were not provisioned', 40)
               for (name, p), need in zip(players.items(), (2, 1))}
    primary = {name: next(p for p in r['pets'] if p['id'] == r['primaryPetId']) for name, r in rosters.items()}
    print('  Player 1 is in package A and package B (its primary pet is in A); Player 2 is in package B.')

    devices = {}
    for name, package in (('Player 1', packages['A']), ('Player 1', packages['B']), ('Player 2', packages['B'])):
        token = 'demo-' + uuid.uuid4().hex
        request(NOTIFICATIONS, 'PUT', f'/v1/notification-devices/{uuid.uuid4()}', {'token': token,
                'platform': 'web', 'packageId': package}, players[name]['token'], key())
        devices[token[-6:]] = f'{name} / {label[package]}'
    print('  Devices: ' + ', '.join(sorted(devices.values())), flush=True)

    print('Player 2 sends Player 1 a friend request; Player 1 invites Player 2 to a guild…', flush=True)
    request(USERS, 'POST', '/v1/friend-requests', {'recipientId': p1['id']}, p2['token'], key(), 201)
    guild = request(GUILD, 'POST', '/v1/guilds', {'name': 'Two packages ' + key()[:8], 'description': ''}, p1['token'], key(), 201)
    invite = request(GUILD, 'POST', f"/v1/guilds/{guild['id']}/invitations", {'recipientId': p2['id']}, p1['token'], key(), 201)
    request(GUILD, 'PUT', f"/v1/guild-invitations/{invite['id']}/decision", {'decision': 'accept'}, p2['token'], key())

    print('A guild raid: Player 1 joins with its package-A pet, Player 2 with its package-B pet…', flush=True)
    monster = request(REGISTRY, 'POST', '/v1/monsters', {'name': 'Two-package target', 'description': '',
                      'spriteUrls': ['https://example.invalid/monster.png'], 'maxHp': 3, 'baseAttack': 0,
                      'weaknesses': [], 'resistances': [], 'specialProperties': ['none']}, admin, key(), 201)
    starts = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=3)
    schedule = request(REGISTRY, 'POST', '/v1/raid-schedules', {'guildId': guild['id'], 'monsterId': monster['id'],
                       'monsterVersion': monster['version'], 'startsAt': starts.isoformat(), 'durationSeconds': 300,
                       'participantLimit': 2, 'rewards': {'globalCurrencyPerParticipant': 20, 'xpPerParticipant': 10}},
                       admin, key(), 201)
    path = '/v1/raids/' + schedule['id']
    eventually(lambda: request(RAIDS, 'GET', '/v1/raids?guildId=' + guild['id'], token=p1['token']),
               lambda x: any(r['id'] == schedule['id'] for r in x['items']), 'the raid did not start', 30)
    for name in ('Player 1', 'Player 2'):
        request(RAIDS, 'POST', path + '/participants', {'primaryPetId': primary[name]['id']}, players[name]['token'], key(), 201)
    deadline = time.time() + 60
    while (status := request(RAIDS, 'GET', path, token=p1['token'])['status']) != 'won':
        assert time.time() < deadline, 'the raid was not won'
        if status == 'active':
            request(RAIDS, 'POST', path + '/attacks', token=p1['token'], key=key())
        time.sleep(1.2)  # the attack cooldown is 1 s

    wanted = {('friend.requested.v1', 'Player 1 / package A'), ('friend.requested.v1', 'Player 1 / package B'),
              ('guild.invited.v1', 'Player 2 / package B'), ('raid.finished.v1', 'Player 1 / package A'),
              ('raid.finished.v1', 'Player 2 / package B')}
    seen = eventually(lambda: pushes(since, devices), lambda s: wanted <= {(t, d) for t, d, _ in s},
                      'expected pushes did not arrive', 40)
    time.sleep(3)  # anything that arrives right after
    seen = pushes(since, devices)
    print('\nPushes Notification sent:')
    for event, device, package in sorted(seen):
        print(f'  {event:<22} -> {device:<22} (sent for {label.get(package, package)})')
    got = {(t, d) for t, d, _ in seen}
    print('\nChecks:')
    check('a message to the user (friend request) reaches Player 1 in both packages',
          {('friend.requested.v1', 'Player 1 / package A'), ('friend.requested.v1', 'Player 1 / package B')} <= got)
    check('Player 2 gets its pushes on its package-B device',
          {('guild.invited.v1', 'Player 2 / package B'), ('raid.finished.v1', 'Player 2 / package B')} <= got)
    check("the raid's result reaches Player 1 only in package A, where its pet fought",
          ('raid.finished.v1', 'Player 1 / package A') in got and ('raid.finished.v1', 'Player 1 / package B') not in got)
    check('every push names the package it was sent for', all(package in label for _, _, package in seen))
    print('\nPush notifications work in both packages.' if not failures else f'\n{len(failures)} check(s) failed.')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
