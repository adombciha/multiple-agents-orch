import os


def test_fsync_is_stubbed_so_slow_disks_do_not_stall_the_suite():
    # A real fsync rejects an invalid descriptor; the autouse conftest stub
    # must accept it. See conftest.skip_fsync for why.
    os.fsync(-1)
