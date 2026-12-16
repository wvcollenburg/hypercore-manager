"""dashboard/vuln_scope.py — notes visible upwards and to peers, mutes lifted only from at or above."""
import rbac
import vuln_scope as vs
from test_rbac import acc, role

G = rbac.Grant
EDIT = role('engineer')            # holds vuln.view / notes.read / note / ack / mute


def note(author, rank, node=None):
    return {'author': author, 'author_rank': rank, 'author_node': node, 'text': 'x'}


NOTES = [note('root', 'root'), note('msp', 'node', 'msp1'), note('cust', 'node', 'cust1'), note('cust-peer', 'node', 'cust1'),
         note('fold', 'node', 'fold1'), note('other-fold', 'node', 'fold2'), note('clus', 'cluster'), note('vmuser', 'vm')]


def seen(a, user, vm='v1', tags=()):
    return [n['author'] for n in vs.visible_notes(NOTES, a, user, 'c1', vm, tags)]


def test_no_engineer_or_viewer_rights_no_view():
    assert 'vuln.view' in EDIT and 'vuln.mute' in EDIT
    assert not any(p.startswith('vuln.') for p in role('viewer') | role('app_manager') | role('backup_manager'))


def test_position_is_the_highest_grant():
    a = acc(G(EDIT, 'node', node_id='fold1'), G(EDIT, 'node', node_id='cust1'), G(EDIT, 'vm', cluster_id='c1', vm_uuid='v1'))
    assert vs.position(a, 'vuln.note', 'c1', 'v1') == ('node', 'cust1')
    assert vs.position(acc(G(EDIT, 'cluster', cluster_id='c1')), 'vuln.note', 'c1', 'v1') == ('cluster', None)
    assert vs.position(acc(G(EDIT, 'tag', cluster_id='c1', tag='web')), 'vuln.note', 'c1', 'v1', ['web']) == ('vm', None)
    assert vs.position(acc(G(EDIT, 'tag', cluster_id='c1', tag='web')), 'vuln.note', 'c1', 'v1', ['db']) is None
    assert vs.position(acc(G(EDIT, 'node', node_id='fold2')), 'vuln.note', 'c1', 'v1') is None
    assert vs.position(acc(G(role('viewer'), 'root')), 'vuln.note', 'c1', 'v1') is None


def test_notes_visible_upwards_and_to_peers_never_downwards():
    assert seen(acc(G(rbac.ALL, 'root')), 'admin') == [n['author'] for n in NOTES]
    assert seen(acc(G(EDIT, 'node', node_id='cust1')), 'cust') == ['cust', 'cust-peer', 'fold', 'other-fold', 'clus', 'vmuser']
    assert seen(acc(G(EDIT, 'node', node_id='fold1')), 'fold') == ['fold', 'clus', 'vmuser']
    assert seen(acc(G(EDIT, 'cluster', cluster_id='c1')), 'clus') == ['clus', 'vmuser']
    assert seen(acc(G(EDIT, 'vm', cluster_id='c1', vm_uuid='v1')), 'vmuser') == ['vmuser']


def test_own_notes_always_visible():
    a = acc(G(EDIT - {'vuln.notes.read'}, 'vm', cluster_id='c1', vm_uuid='v1'))
    assert seen(a, 'vmuser') == ['vmuser']
    assert seen(a, 'nobody') == []


def test_lifting_a_mute_follows_the_hierarchy():
    cust_mute = {'scope': 'vm', 'author_rank': 'node', 'author_node': 'cust1'}
    fold = acc(G(EDIT, 'node', node_id='fold1'))
    assert not vs.may_lift(fold, 'vuln.mute', cust_mute, 'c1', 'v1'), 'set higher up: not lifted lower down'
    assert vs.may_lift(acc(G(EDIT, 'node', node_id='cust1')), 'vuln.mute', cust_mute, 'c1', 'v1'), 'peer'
    assert vs.may_lift(acc(G(EDIT, 'node', node_id='msp1')), 'vuln.mute', cust_mute, 'c1', 'v1'), 'higher up'
    vm_mute = {'scope': 'vm', 'author_rank': 'vm'}
    assert vs.may_lift(fold, 'vuln.mute', vm_mute, 'c1', 'v1')
    assert not vs.may_lift(acc(G(role('viewer'), 'root')), 'vuln.mute', vm_mute, 'c1', 'v1'), 'needs vuln.mute'


def test_lifting_a_wide_mute_needs_the_whole_scope():
    folder_mute = {'scope': 'folder', 'folder_id': 'fold1', 'author_rank': 'node', 'author_node': 'fold1'}
    vm_only = acc(G(EDIT, 'vm', cluster_id='c1', vm_uuid='v1'))
    assert not vs.may_lift(vm_only, 'vuln.mute', folder_mute, 'c1', 'v1')
    clus = acc(G(EDIT, 'cluster', cluster_id='c1'))
    assert not vs.may_lift(clus, 'vuln.mute', folder_mute, 'c1', 'v1')
    assert vs.may_lift(clus, 'vuln.mute', {'scope': 'cluster', 'author_rank': 'cluster'}, 'c1', None)
    assert vs.may_lift(acc(G(EDIT, 'node', node_id='fold1')), 'vuln.mute', folder_mute, 'c1', 'v1')


def test_a_tag_mute_needs_the_tag_or_the_whole_cluster():
    web = acc(G(EDIT, 'tag', cluster_id='c1', tag='web'))
    assert vs.may_tag(web, 'vuln.mute', 'c1', 'web') and not vs.may_tag(web, 'vuln.mute', 'c1', 'db')
    assert not vs.may_tag(web, 'vuln.mute', 'c2', 'web'), 'the tag on this cluster only'
    assert not vs.may_tag(acc(G(EDIT, 'vm', cluster_id='c1', vm_uuid='v1')), 'vuln.mute', 'c1', 'web'), 'one VM is not every VM with its tag'
    assert vs.may_tag(acc(G(EDIT, 'cluster', cluster_id='c1')), 'vuln.mute', 'c1', 'web')
    assert vs.tag_position(web, 'vuln.mute', 'c1', 'web') == ('vm', None)
    tag_mute = {'scope': 'tag', 'tag': 'web', 'author_rank': 'vm'}
    assert vs.may_lift(web, 'vuln.mute', tag_mute, 'c1', None)
    assert not vs.may_lift(acc(G(EDIT, 'vm', cluster_id='c1', vm_uuid='v1')), 'vuln.mute', tag_mute, 'c1', 'v1')
    assert not vs.may_lift(web, 'vuln.mute', dict(tag_mute, author_rank='cluster'), 'c1', None), 'set higher up'
