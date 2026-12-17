# Turns transparent huge pages (THP) off for this process and everything it
# runs, then runs the given command:
#
#   perl thp-off.pl entrypoint.sh dragonfly --logtostderr ...
#
# Dragonfly 2.2+ does this itself (dragonflydb/dragonfly#8953); this does the
# same for v2.0.2, whose mimalloc has no option for it. The setting survives
# exec and the entrypoint's setpriv. Check it with:
#   grep THP_enabled /proc/$(pgrep -x dragonfly)/status    # 0 = off
use strict;
use warnings;
use POSIX ();

my %prctl_syscall = (x86_64 => 157, aarch64 => 167);
my $arch = (POSIX::uname())[4];
my $nr = $prctl_syscall{$arch} or die "thp-off: unknown architecture $arch\n";
my $PR_SET_THP_DISABLE = 41;
syscall($nr, $PR_SET_THP_DISABLE, 1, 0, 0, 0) == 0
    or die "thp-off: prctl(PR_SET_THP_DISABLE) failed: $!\n";
exec @ARGV or die "thp-off: cannot run $ARGV[0]: $!\n";
