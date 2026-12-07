# The shared overlay staging for the cloud-image guests (#1313),
# extracted from the Debian and Fedora builds: the two overlay
# bodies carried 476 of their 773 lines byte-identical, and most
# of the rest re-worded the same comments. One module now stages
# the whole shared set — the agent toolchain (#266, #268), the
# pi configuration (the model-discovery extension, the screenshot
# extension, the default settings), and the posture files: the
# serial-console autologin (#481), the net module load, the
# nested-KVM module and inner-egress stack a workspace running
# msksd itself needs (#82), a stable hostname, the sshd posture
# the TCP service plane rides (#110), the sudoers grant behind
# the workspace user's sudo (#169), the cloud-init dropins, the
# fstab's /home mount, and the home-volume mount retry (#688).
# The comment drift merged with the extraction: one paragraph per
# reason, not two wordings of the same reason.
#
# The flavor owns the genuine deltas, passed as arguments: the
# unit-name mapping — sshd's service and socket names (#819:
# Debian's openssh names them ssh.service/ssh.socket, Fedora's
# sshd.service/sshd.socket), the network manager the address-wait
# orders after, and the comment line the cloud-init network
# dropin carries — plus its own leg (flavorLeg), the network
# staging:
# Debian stages systemd-networkd's units, enablement, and the
# boot-diet masks; Fedora's image runs NetworkManager, whose
# default policy already takes a DHCP address on any ethernet it
# finds, so it stages no leg at all.
#
# The NixOS flavor is not a caller: it reaches the same posture
# through its NixOS configuration (nix/guest-nixos-configuration
# .nix), not through an overlay stage.
#
# A cloud-image flavor builds its overlay with mkGuestOverlay:
#
#   (pkgs.callPackage ./guest-overlay.nix { }).mkGuestOverlay {
#     inherit toolchain agentNodeTarball flavorLeg;
#     inherit (sharedFacts) console kvmModprobe;
#     sshUnit = "ssh";
#     networkService = "systemd-networkd.service";
#     networkComment = "# msks: networkd (see 80-msks-egress.network) owns the NIC.";
#   }
{
  pkgs,
}:

{
  # toolchain and agentNodeTarball: the shared agent-toolchain
  # derivations (nix/agent-toolchain.nix) and the flavor's pinned
  # official Node tarball. console: the console device
  # (ttyS0/ttyAMA0) the getty dropin targets. kvmModprobe: the
  # nested-KVM unit's per-arch modprobe line. Both are facts that
  # do not vary by flavor (#1314): every caller passes them from
  # guest-common.nix's archFacts table (sharedFacts), never from
  # a table of its own. sshUnit: the flavor's sshd unit stem —
  # the service, the socket, and the dropin directory all derive
  # from it. networkService: the
  # network manager unit the address-wait orders after.
  # networkComment: the comment line the cloud-init network dropin
  # carries — the flavor's own naming of the NIC manager that
  # owns whatever NIC appears. flavorLeg: the flavor's own
  # staging, run after the
  # shared set ("" when the flavor stages nothing — Fedora's
  # NetworkManager). name: the derivation's name.
  mkGuestOverlay =
    {
      toolchain,
      agentNodeTarball,
      console,
      kvmModprobe,
      sshUnit,
      networkService,
      networkComment,
      flavorLeg ? "",
      name ? "msks-guest-overlay",
    }:
    pkgs.runCommand name { nativeBuildInputs = [ pkgs.gnutar ]; } ''
      set -eu
      mkdir -p \
        $out/home \
        $out/usr/bin \
        $out/etc/cloud/cloud.cfg.d \
        $out/etc/sudoers.d \
        $out/etc/ssh/sshd_config.d \
        $out/etc/udev/rules.d \
        $out/etc/systemd/system/serial-getty@${console}.service.d \
        $out/etc/systemd/system/${sshUnit}.service.d \
        $out/etc/systemd/system/multi-user.target.wants \
        $out/etc/modules-load.d

      printf 'msks-guest\n' > $out/etc/hostname

      # The agent toolchain's system-wide half (#266, #1428,
      # #1429, #1430): pinned Node from the official tarball under
      # /usr/local — root-owned, on every account's default PATH.
      # Node is the interpreter the per-user pi's `env node`
      # shebang resolves; npm rides beside it for `pi update`'s own
      # child. The per-user tools — pi (#1428), Claude Code
      # (#1429), and herdr (#1430) — stage through the homes loop
      # below. The pins move with an image rebuild; a workspace
      # that already booted keeps what it has.
      mkdir -p $out/usr/local/lib/node_modules
      tar -xzf ${agentNodeTarball} \
        -C $out/usr/local --strip-components=1

      # herdr (#1430) moved out of /usr/local into the per-user
      # install the homes loop stages: nothing herdr-shaped stays
      # under it.
      test ! -e $out/usr/local/bin/herdr
      test ! -e $out/usr/local/share/doc/herdr

      # Claude Code (#1429) moved out of /usr/local into the
      # per-user native install the homes loop stages: nothing
      # claude-shaped stays under it.
      test ! -e $out/usr/local/bin/claude
      test ! -e $out/usr/local/lib/node_modules/@anthropic-ai

      # The pi seeds (#266, #1197, #616, #1204, #1428): staged
      # into the two homes — /etc/skel, which every account the
      # identity seed provisions copies the skeleton from, and
      # root's own home, since root seeds no skeleton. pi
      # discovers extensions from per-user directories only, so
      # these are the image-side homes of the files each login
      # user ends up with; a user's later edits are theirs
      # (nothing ever re-overwrites them). The screenshot
      # extension is a directory — pi discovers index.ts and
      # leaves the capture module beside it alone (plain node
      # runs that module: the smoke test's probe), and its
      # package.json marks it an ES module and declares no
      # manifest. The settings hide the model's thinking blocks
      # in the transcript and run regular mode, keeping the
      # transcript in the terminal's scrollback. The managed
      # install is the same story per home (#1428): the launcher
      # at `~/.local/bin/pi` and the release tree it execs, the
      # layout `pi update` rewrites in place without root. The
      # Claude Code native install rides the same delivery
      # (#1429): the versioned binary at
      # `~/.local/share/claude/versions/<version>` and the
      # `~/.local/bin/claude` launcher — the layout `claude
      # update` writes its newer selves into and re-points, the
      # user's own to run and to update. The herdr install rides
      # it too (#1430): the static binary at `~/.local/bin/herdr`
      # with its license beside it — the file `herdr update`
      # renames its newer self over, the user's own to replace.
      for home in $out/etc/skel $out/root; do
        install -D -m 0644 ${./guest-pi-extension.ts} \
          "$home"/.pi/agent/extensions/llm-models.ts
        install -D -m 0644 ${./guest-pi-screenshot/index.ts} \
          "$home"/.pi/agent/extensions/msks-screenshot/index.ts
        install -D -m 0644 ${./guest-pi-screenshot/capture.ts} \
          "$home"/.pi/agent/extensions/msks-screenshot/capture.ts
        install -D -m 0644 ${./guest-pi-screenshot/package.json} \
          "$home"/.pi/agent/extensions/msks-screenshot/package.json
        install -D -m 0644 ${./guest-pi-settings.json} \
          "$home"/.pi/agent/settings.json
        cp -r "${toolchain.piManagedUserInstall}/.pi/agent/bin" \
          "$home"/.pi/agent/bin
        cp -r "${toolchain.piManagedUserInstall}/.pi/agent/install" \
          "$home"/.pi/agent/install
        mkdir -p "$home"/.local
        cp -r "${toolchain.piManagedUserInstall}/.local/bin" \
          "$home"/.local/bin
        mkdir -p "$home"/.local/share
        cp -r "${toolchain.claudeUserInstall}/.local/share/claude" \
          "$home"/.local/share/claude
        # Store copies carry the store's read-only mode bits, and
        # these trees must be the user's to write (`pi update`
        # stages releases into its tree, `claude update` versions
        # into its own, `herdr update` renames its newer self over
        # the binary): put the write bits back the copy
        # propagated away — before the claude launcher lands, so
        # the link writes into a writable dir.
        chmod -R u+w "$home"/.pi/agent/bin \
          "$home"/.pi/agent/install "$home"/.local
        # herdr (#1430): the binary lands writable by its own
        # install mode — the file `herdr update` renames over.
        install -D -m 0755 \
          "${toolchain.herdrUserInstall}/.local/bin/herdr" \
          "$home"/.local/bin/herdr
        install -D -m 0644 \
          "${toolchain.herdrUserInstall}/.local/share/doc/herdr/LICENSE" \
          "$home"/.local/share/doc/herdr/LICENSE
        ln -s \
          ../share/claude/versions/${toolchain.claudeVersion} \
          "$home"/.local/bin/claude
      done

      # The PATH hook (#1428): `~/.local/bin` on every login
      # PATH, root included. /etc/profile's profile.d loop
      # reaches both distros' login shells; the hook guards
      # against a second source in one shell.
      install -D -m 0644 ${./guest-pi-path.sh} \
        $out/etc/profile.d/msks-pi-local-bin.sh

      # The sshd posture (#110): every login is a key login. The
      # image ships sshd enabled — Debian's genericcloud base
      # already carries its own PasswordAuthentication no — and
      # the dropin states the full contract where sshd reads it
      # first (Include is the config's opening line, and first
      # match wins). Root may log in with a
      # key — the console-planted identity of #110's tests, the
      # msksd-minted key of #111 — and never with a password.
      #
      # Authentication policy only, never algorithm policy: no
      # cipher, MAC, key-exchange, or host-key lists land here —
      # the platform's OpenSSH keeps its own defaults (#115 —
      # identities ride the mint's setting, Ed25519 by default,
      # #138).
      printf '%s\n' \
        '# msks (#110): key-only login; the forward is the road in.' \
        'PasswordAuthentication no' \
        'KbdInteractiveAuthentication no' \
        'PermitRootLogin prohibit-password' \
        '# #1194: the screenshot pipe asks sshd to bind a loopback' \
        '# listener; the default says yes, this pins the contract.' \
        'AllowTcpForwarding yes' \
        '# #1302: the session terminal-identity environment crosses' \
        '# (TERM rides the pty request; these names ride SendEnv),' \
        '# so programs inside feature-detect the terminal they' \
        '# render through. Capability words a program reads to' \
        '# pick its rendering, nothing a restricted environment' \
        '# cares about; the directive adds to any list the stock' \
        '# config carries. The list mirrors msks.client.ssh' \
        '# FORWARDED_ENV, pinned together by test_guestassets.py.' \
        'AcceptEnv TERM_PROGRAM COLORTERM PI_IMAGE_PROTOCOL' \
        > $out/etc/ssh/sshd_config.d/00-msks.conf

      # The admin group's sudo (#169, #248): passwordless root for
      # every member of wheel, carrying the shipped workspace user
      # and any login user the identity seed (#248) joins at first
      # boot. The grant rides the GROUP because the group is
      # image-shipped state the policy names: the seed creates
      # accounts and joins them, never sudo configuration. The
      # password is locked by design (the console helper and ssh
      # keys are the road in), so NOPASSWD is the only form that
      # can ever run. The pack stage sets the 0440 sudoers mode:
      # the store rewrites the built file's group bits (0440 lands
      # 0444), and the tar hop's chmod -R u+w would widen it again
      # before mke2fs packs the tree.
      printf '%s\n' \
        '# msks (#169): the wheel group administers this VM.' \
        '%wheel ALL=(ALL) NOPASSWD:ALL' \
        > $out/etc/sudoers.d/msks

      # Host keys come from the image's own first-boot generation
      # (the flavor's sshd-keygen unit, wanted by its sshd service
      # on ConditionFirstBoot): they land on the root overlay, so
      # they survive stop/start with the overlay (#14) and each
      # workspace owns its own keys — nothing here to stage.

      # sshd waits for the interface to have its address (#110): the
      # forward path dials the guest's tap address, and the ordering
      # puts listening behind DHCP instead of ahead of it. A scoped
      # oneshot, NOT systemd's wait-online: this guest boots with no
      # NIC at all in the no-egress posture, and a link-less network
      # manager never reaches "online" — wait-online would stall
      # those boots at network-online.target. The NIC check lives in
      # ExecCondition (systemd path conditions do not glob — a
      # literal e* path never exists): with no NIC beyond lo the unit
      # is skipped and sshd listens immediately (nothing can reach it
      # anyway); the 15s ceiling never blocks the port beyond a slow
      # DHCP. The unit names are the flavor's own (#819): Debian's
      # openssh names the daemon ssh.service with ssh.socket beside
      # it, Fedora's sshd.service with sshd.socket and no ssh alias —
      # wiring that names a unit the image does not carry leaves the
      # wait unit never pulled in and the ordering dead. Each
      # flavor's root build asserts the named units exist in the
      # extracted tree.
      cat > $out/etc/systemd/system/msks-wait-address.service <<'WAITUNIT'
      [Unit]
      Description=msks: sshd listens once the NIC has its address
      After=${networkService}
      Before=${sshUnit}.service ${sshUnit}.socket

      [Service]
      Type=oneshot
      RemainAfterExit=yes
      ExecCondition=/bin/sh -c 'ip -o link show 2>/dev/null | grep -qv "lo:"'
      ExecStart=/bin/sh -c 'for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do ip -4 -o addr show scope global 2>/dev/null | grep -q . && exit 0; sleep 1; done'
      WAITUNIT
      printf '%s\n' \
        '[Unit]' \
        'Wants=msks-wait-address.service' \
        'After=msks-wait-address.service' \
        > $out/etc/systemd/system/${sshUnit}.service.d/10-after-address.conf

      # cloud-init (#41): the workspace's cidata seed is NoCloud's own
      # format. Two dropins pin the behavior the msks contract needs:
      # the datasource list stops cloud-init probing EC2/OpenStack/
      # network sources (the seed disk answers immediately), and
      # network rendering stays off — the flavor's NIC manager owns
      # whatever NIC appears, taking its address from the daemon's own
      # DHCP (#52), so cloud-init must not fight it with a renderer.
      printf '%s\n' \
        '# msks: the cidata seed disk is the only datasource.' \
        'datasource_list: [ NoCloud, None ]' \
        > $out/etc/cloud/cloud.cfg.d/99-msks-datasources.cfg
      printf '%s\n' \
        '${networkComment}' \
        'network: {config: disabled}' \
        > $out/etc/cloud/cloud.cfg.d/99-msks-network.cfg
      # /etc/hosts carries the workspace's name (#376):
      # manage_etc_hosts in `localhost` mode makes the base
      # image's update_etc_hosts module add the conventional
      # 127.0.1.1 record naming the host, in place, whenever the
      # entry does not already name the host — the file's other
      # entries stay in place (the `true` mode would re-render
      # the whole file from the distro template on every boot).
      # Name resolution does not wait on the record: the base
      # image's nsswitch answers the local hostname already —
      # this is the plain files-source record for anything
      # reading /etc/hosts directly.
      printf '%s\n' \
        '# msks (#376): update_etc_hosts adds the conventional' \
        '# 127.0.1.1 record naming the host, in place.' \
        'manage_etc_hosts: localhost' \
        > $out/etc/cloud/cloud.cfg.d/99-msks-etc-hosts.cfg
      # cloud-init creates no accounts (#171): the image ships the
      # msks workspace user (#63), and the identity seed makes its
      # home — the base image's own default account (Debian's
      # genericcloud would mint the 'debian' user; Fedora's
      # Generic image carries a `users:` list of its own) never
      # comes into being. The dropin must keep lexicographically
      # sorting at (or after) the tail of cloud.cfg.d: cloud-init
      # merges the directory in sort order, and the later-sorted
      # dropin's empty `users` list is the one that wins.
      printf '%s\n' \
        '# msks (#171): the image ships the msks user (#63);' \
        '# cloud-init creates no accounts and the identity seed' \
        '# makes the home.' \
        'users: []' \
        > $out/etc/cloud/cloud.cfg.d/99-msks-users.cfg

      # The image's fstab mounts its filesystems by the cloud
      # image's own device identity — PARTUUID from the partition
      # table on Debian, btrfs subvolume UUIDs on Fedora — and a
      # direct kernel boot presents a bare ext4, so those device
      # jobs can never start and systemd stalls at boot. The
      # kernel cmdline names the root device; systemd mounts the
      # pseudo-filesystems itself.
      #
      # /home is the workspace's second persistent disk (#14): the
      # host-side ext4 volume, labeled msks-home at mkfs time and
      # attached as a second virtio-blk disk. Mounting by label (not
      # /dev/vdb) keeps /home on the right device even if the disk
      # order ever shifts. nofail plus a device timeout keeps a boot
      # without the volume (a demo VM, a pre-#14 image) moving
      # instead of stalling the default 90s.
      #
      # The timeout must survive a slow udev coldplug: the device job
      # for /dev/disk/by-label/msks-home is enqueued at sysinit start,
      # before udevd itself runs, and udevd must probe the volume for
      # its label before the clock expires — else home.mount fails for
      # the whole boot (nofail keeps the boot moving, and the fstab
      # unit itself never retries — the udev rule right below re-asks
      # for the mount when the disk arrives, #688). A first boot from
      # a fresh overlay is the slow case: every root read is a
      # copy-on-write miss against the backing image, and module
      # loading and journal writes compete with the coldplug for the
      # same I/O. 30s covers it; a boot without the volume pays the
      # same 30s once, in parallel with the rest of boot, and
      # continues.
      printf '%s\n' \
        '# msks: root comes from the kernel cmdline; no swap.' \
        '# /home is the second persistent disk (#14), labeled msks-home.' \
        'LABEL=msks-home /home ext4 defaults,nofail,x-systemd.device-timeout=30s 0 2' \
        > $out/etc/fstab

      # The home-volume mount retry (#688): a boot whose device job
      # expires before udev's by-label symlink lands leaves home.mount
      # failed as a dependency, and systemd never retries a failed
      # fstab mount — the seed's #686 retry heals exactly first boot
      # (the seed is per-instance), so a RESTARTED workspace that
      # loses the same race came up with /home down until a manual
      # start (observed on the macOS nested stack). The rule fires
      # when the labeled disk's udev event completes — the same
      # moment the by-label symlink appears, the moment the manual
      # start was observed to mount instantly — and asks for the
      # start again. Sorted at 99 so every distro rule (the blkid
      # import that sets ID_FS_LABEL rides 60-persistent-storage)
      # has run first. add|change, not add alone: a partition-table
      # rescan revalidates the label on a change event; the start is
      # idempotent either way (a fast boot's mount job already ran,
      # and --no-block enqueues without waiting, keeping the RUN the
      # short-lived foreground task udev rules are limited to). A
      # deliberate stop of home.mount does not hold past the next
      # matching event — the fstab's standing policy is "mounted",
      # and a later change event remounts; an operator taking /home
      # down does it with the rule in mind.
      cat > $out/etc/udev/rules.d/99-msks-home-mount.rules <<'HOMERULE'
      # msks (#688): mount the home volume when its disk arrives.
      ACTION=="add|change", SUBSYSTEM=="block", ENV{ID_FS_LABEL}=="msks-home", RUN+="/usr/bin/systemctl --no-block start home.mount"
      HOMERULE

      # Egress networking (#52): a workspace created with egress boots
      # with a virtio-net NIC; everything else presents none. The
      # module loads at boot either way (udev would autoload it on
      # device discovery too), so nothing waits on a cold probe.
      printf '%s\n' \
        '# The virtio-net driver for egress NICs (#52).' \
        'virtio_net' \
        > $out/etc/modules-load.d/msks-net.conf

      # The nested-msks stack (#82): a workspace running msksd needs
      # the same kernel modules a deployment host loads — tun for the
      # per-inner-workspace taps, the nftables/NAT set the daemon's
      # rulesets name — so a workspace can host workspaces itself.
      # The interactive-consent pieces (reject/NFQUEUE) stay out of
      # this deterministic load set: the daemon's ruleset autoloads
      # them from the shipped module tree when it installs (#552).
      # KVM does NOT ride this file: which flavor loads depends on the
      # host CPU, and a modules-load.d entry that fails leaves
      # systemd-modules-load.service failed (a degraded boot) — the
      # oneshot service below picks the flavor and swallows a host
      # without nested virt.
      printf '%s\n' \
        '# msks: the inner-egress stack (#82); KVM loads via its unit.' \
        'tun' \
        'nf_tables' \
        'nft_chain_nat' \
        'nft_masq' \
        'nft_ct' \
        'nf_nat' \
        'nf_conntrack' \
        > $out/etc/modules-load.d/msks-egress.conf

      # The nested-KVM module for inner workspace VMs (#82): which
      # flavor loads depends on the host CPU, so a shell picks, and a
      # workspace booted where vmx does not reach (a host without
      # nested virt) still boots — the unit stays active (exited)
      # and /dev/kvm simply never appears. udev makes the node when
      # a module registers; root (the only inner-daemon operator
      # today) opens it regardless of the kvm group's mode bits.
      printf '%s\n' \
        '[Unit]' \
        'Description=msks nested-KVM module (inner workspace VMs, #82)' \
        'After=systemd-modules-load.service' \
        ''' \
        '[Service]' \
        'Type=oneshot' \
        'ExecStart=/bin/sh -c "${kvmModprobe}"' \
        'RemainAfterExit=yes' \
        ''' \
        '[Install]' \
        'WantedBy=multi-user.target' \
        > $out/etc/systemd/system/msks-kvm.service
      ln -s ../msks-kvm.service \
        $out/etc/systemd/system/multi-user.target.wants/msks-kvm.service

      # The console (#481): the console device carries both the
      # kernel console and an autologin root getty — the daemon
      # bridges the serial device's socket to the client. TERM is
      # pinned because a bare drop-in inherits none; readline turns
      # off without it (#61). systemd-getty-generator instantiates
      # the serial unit from the console= kernel argument, so the
      # dropin applies the moment the unit exists. The After=
      # mirrors the NixOS image's console drop-in: the prompt is
      # the readiness signal, so it waits for cloud-init's init
      # stage (the seed's hostname — an interactive bash freezes
      # $HOSTNAME at startup) and for home.mount to settle (a
      # write before the volume mounts lands on the overlay and
      # disappears behind the mount). The init stage's completion
      # unit is cloud-init-network.service: systemd silently drops
      # an After= that names a unit the image does not carry
      # (#818 — Debian 13's cloud-init dropped the
      # cloud-init.service name; Fedora's cloud-init-main.service
      # signals ready before any stage runs), and the
      # unit-existence check at the end of each root build catches
      # a rename now.
      printf '%s\n' \
        '[Unit]' \
        'After=cloud-init-network.service home.mount' \
        '[Service]' \
        'Environment=TERM=xterm' \
        'ExecStart=' \
        'ExecStart=-/sbin/agetty --autologin root --noclear %I $TERM' \
        > $out/etc/systemd/system/serial-getty@${console}.service.d/autologin.conf

      # The flavor's own leg (#1313): the network staging and
      # whatever else the flavor owns beyond the shared set, run
      # last.
      ${flavorLeg}
    '';
}
