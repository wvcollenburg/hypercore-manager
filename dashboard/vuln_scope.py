"""
vuln_scope.py — who sees a note on a vulnerability finding, and who may lift a mute (plans/PLAN-vuln-scan.md).

A note is visible to its author, to peers at the same level and to people higher up the tree, never lower down.
A mute set higher up cannot be lifted lower down. Both rest on one idea: the *position* through which a user
reaches a VM for a permission, from high to low:

  root      a grant on the whole installation
  node      a grant on an MSP, customer or folder covering the VM's cluster (the highest such node counts)
  cluster   a grant on the VM's cluster itself
  vm        a tag or VM grant

A reader at position R may read (and lift) what an author at position A wrote when A is at or below R: root sees
everything; a node sees nodes at or below itself and every cluster or VM position (those lie below any node that
covers the cluster); a cluster sees cluster and VM positions; a VM position sees VM positions. Pure functions.
"""
from __future__ import annotations

import rbac

RANKS = ('root', 'node', 'cluster', 'vm')


def position(acc: rbac.Access, perm: str, cluster_id: str, vm_uuid: str, vm_tags=()) -> tuple[str, str | None] | None:
    """(rank, node_id) of the highest place through which this user holds `perm` on the VM; None without it."""
    if acc.superuser:
        return ('root', None)
    top_node, top_depth = None, None
    has_cluster = has_vm = False
    tags = set(vm_tags or ())
    for g in acc.grants:
        if perm not in g.effective():
            continue
        if g.kind == 'root':
            return ('root', None)
        if g.kind == 'node' and acc.tree.cluster_within(cluster_id, g.node_id):
            depth = len(acc.tree.ancestors(g.node_id))
            if top_depth is None or depth < top_depth:
                top_node, top_depth = g.node_id, depth
        elif g.kind == 'cluster' and g.cluster_id == cluster_id:
            has_cluster = True
        elif g.cluster_id == cluster_id and ((g.kind == 'vm' and g.vm_uuid == vm_uuid) or (g.kind == 'tag' and g.tag in tags)):
            has_vm = True
    if top_node is not None:
        return ('node', top_node)
    if has_cluster:
        return ('cluster', None)
    if has_vm:
        return ('vm', None)
    return None


def at_or_below(reader: tuple[str, str | None] | None, author_rank: str, author_node: str | None, tree: rbac.Tree) -> bool:
    """Is the author's position at or below the reader's (same level counts: peers)."""
    if reader is None or author_rank not in RANKS:
        return False
    rank, node = reader
    if rank == 'root':
        return True
    if rank == 'node':
        if author_rank == 'root':
            return False
        if author_rank == 'node':
            return bool(author_node) and tree.is_within(author_node, node)
        return True
    if rank == 'cluster':
        return author_rank in ('cluster', 'vm')
    return author_rank == 'vm'


def visible_notes(notes: list[dict], acc: rbac.Access, username: str | None, cluster_id: str, vm_uuid: str,
                  vm_tags=()) -> list[dict]:
    """The notes this user may read on one VM: their own, and those at or below their vuln.notes.read position."""
    pos = position(acc, 'vuln.notes.read', cluster_id, vm_uuid, vm_tags)
    out = []
    for n in notes:
        mine = username is not None and n.get('author') == username
        if mine or at_or_below(pos, n.get('author_rank'), n.get('author_node'), acc.tree):
            out.append(dict(n, mine=mine))
    return out


def may_lift(acc: rbac.Access, perm: str, decision: dict, cluster_id: str, vm_uuid: str | None, vm_tags=()) -> bool:
    """May this user end an acknowledgement or mute: they hold `perm` there, at or above where it was set.
    A mute on a cluster or folder needs the permission on that whole scope, one on a tag the permission there."""
    if decision.get('scope') == 'folder':
        if not acc.can(perm, node_id=decision.get('folder_id')):
            return False
        pos = _scope_position(acc, perm, cluster_id)
    elif decision.get('scope') == 'tag':
        pos = tag_position(acc, perm, cluster_id, decision.get('tag') or '')
    elif decision.get('scope') == 'cluster':
        if not acc.can(perm, cluster_id):
            return False
        pos = _scope_position(acc, perm, cluster_id)
    else:
        pos = position(acc, perm, cluster_id, vm_uuid or '', vm_tags)
    return at_or_below(pos, decision.get('author_rank'), decision.get('author_node'), acc.tree)


def may_tag(acc: rbac.Access, perm: str, cluster_id: str, tag: str) -> bool:
    """May this user decide for every VM carrying `tag` on this cluster: the permission on the whole cluster, or a
    grant on that very tag. A grant on one VM does not reach the other VMs with its tag."""
    if not tag:
        return False
    if acc.can(perm, cluster_id):
        return True
    return any(perm in g.effective() and g.kind == 'tag' and g.cluster_id == cluster_id and g.tag == tag
               for g in acc.grants)


def tag_position(acc: rbac.Access, perm: str, cluster_id: str, tag: str):
    """The position for a tag-wide action: VM grants do not count, a grant on the tag does."""
    return position(acc, perm, cluster_id, '\0', (tag,)) if may_tag(acc, perm, cluster_id, tag) else None


def _scope_position(acc: rbac.Access, perm: str, cluster_id: str):
    """The position for a cluster-wide action: tag and VM grants do not count."""
    pos = position(acc, perm, cluster_id, '\0', ())
    return pos if pos and pos[0] != 'vm' else None
