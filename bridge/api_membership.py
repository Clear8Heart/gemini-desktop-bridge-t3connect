"""Validation shared by pairing, runtime, voting and scheduling."""
from __future__ import annotations

import hashlib
import json
import re

LEGACY_MEMBERS = frozenset(('deemac','lamac','win-mac'))


def node_name(value):
    # 48 + len('turn__') + 24 hex digits fits the 80-character desktop task ID.
    if (not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,47}',value)
            or '..' in value or value.casefold()=='auto'):
        raise ValueError('Invalid node name: use 1–48 ASCII letters, digits, dots, hyphens or underscores')
    return value


def membership(names):
    if isinstance(names,(str,bytes)):
        raise ValueError('Expected a node list')
    names = tuple(node_name(name) for name in names)
    if not names or len(set(n.casefold() for n in names))!=len(names):
        raise ValueError('A cluster needs distinct, nonempty node names')
    return frozenset(names)


def majority(count):
    if type(count) is not int or count<1:
        raise ValueError('Node count must be a positive integer')
    return count//2+1


def turn_prefix(name):
    # Native task IDs cannot contain dots. A leading underscore is reserved for
    # encoded names and cannot collide with a valid literal node name.
    tag = '_'+hashlib.sha256(name.encode()).hexdigest()[:32] if '.' in name else name
    return 'turn_'+tag+'_'


def roster_id(pins):
    # Use public identities, not addresses, paths or mutable tuning parameters.
    pairs = sorted((name,hashlib.sha256(der).hexdigest()) for der,name in pins.items())
    return hashlib.sha256(json.dumps(pairs,separators=(',',':')).encode()).hexdigest()


def profiles_for(config):
    nodes = config.get('nodes')
    if not isinstance(nodes,dict) or config.get('name') not in membership(nodes):
        raise ValueError('Local device must be a configured member')
    count = config.get('expected_count',len(nodes))
    majority(count)
    if count != len(nodes):
        raise ValueError(f'Expected {count} nodes including this Mac, paired {len(nodes)}')
    managers = config.get('manage_from',[])
    if not isinstance(managers,list) or not all(isinstance(n,str) and n in nodes for n in managers):
        raise ValueError('Only configured members can manage this Mac')
    profiles = {}
    for name, row in nodes.items():
        if not isinstance(row,dict):
            raise ValueError('Invalid node profile')
        default = 2 if name=='win-mac' else 3
        cap = row.get('capacity',row.get('max_capacity',default))
        maximum = row.get('max_capacity',max(default,cap) if type(cap) is int else default)
        role = row.get('role','standby' if name=='deemac' else 'primary')
        weight = row.get('weight',2 if name=='deemac' else 1)
        group = row.get('account_group',{'deemac':'B','lamac':'A','win-mac':'A'}.get(name,name))
        if (type(cap) is not int or type(maximum) is not int or not 1<=cap<=maximum
                or type(weight) is not int or not 1<=weight<=20 or role not in ('primary','standby')
                or not isinstance(group,str) or not group.strip()):
            raise ValueError(f'Invalid capacity, weight, role or account group for {name}')
        profiles[name] = dict(row,capacity=cap,max_capacity=maximum,role=role,weight=weight,account_group=group)
    return profiles
