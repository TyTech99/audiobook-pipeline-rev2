# Build a sandbox VM pool on a host

You are the agent running locally on the target host with root or sudo. This
document is your complete instruction set: the image manifest is Appendix A and
the report-back fields are Appendix B. Follow the steps in order and report the
Appendix B values to the sender at the end.

Purpose: a disposable Incus VM for tests and smoke checks, isolated from the
canonical workloads on the host. A sandbox guest's whole lifecycle is init,
start, test, destroy.

## 1. Preconditions — check before inventory

Stop and report if any fails:

- Linux with `svm` (AMD) or `vmx` (Intel) in `/proc/cpuinfo` and KVM usable.
- An initialized Incus daemon: `incus info` answers. Record the socket path for
  this install type (deb and snap differ).
- Root or sudo on this host for one-time setup.
- Operator access recorded: `id` groups, whether `incus info` works without
  sudo or only with sudo, and the socket path in use.

Storage selection is an inventory measurement, not a precondition.

## 2. Inventory

Record the exact command output for each:

- OS, kernel, CPU count, virtualization flag, nested KVM parameter value.
- `MemAvailable` from `/proc/meminfo` (the `available` column of `free -h`).
- Free disk on `/` and each candidate storage path, with filesystem type and
  source from `findmnt -T <path>`.
- Existing guests with vCPU, RAM, and disk allocations.
- Existing networks and subnets: LAN, VPN, Docker bridges, Incus bridges, and
  the guests on each. Identify canonical guests and networks from the live
  listing and the host's existing card.
- Storage pools and images, with fingerprints.
- Measured memory consumers for the reserve: local inference process RSS (`ps`),
  container totals (`docker stats`), host reserve.
- Operator access facts from the precondition check.

## 3. Parameters and max concurrent

Record inputs, reserves, and arithmetic in the card. Static defaults from
Appendix A: project/pool/bridge/profile names, golden alias, root disk size.
Measured at inventory: host alias, hypervisor and QEMU versions, socket path,
storage source path, bridge subnet, profile CPU and memory.

Derive `max_concurrent` as the smallest of three bounds:

- Memory: `floor((MemAvailable - reserves) / (VM RAM + per-VM overhead))`.
  Itemize reserves by measured consumer (inference RSS, containers, host
  reserve, canonical guests). Measure per-VM overhead from the probe VM's
  host-side QEMU RSS; until measured, carry a planning value recorded in the
  card and re-derive after the probe.
- Disk: `floor((pool free space - reserve) / expected used per VM)`, using
  measured golden-image usage plus test-data slack.
- CPU: `floor((usable vCPU - reserves) / VM vCPU)`, with any overcommit
  recorded as a decision.

Show each bound with substituted measured numbers and the resulting cap.

## 4. Sandbox project (host admin, before storage)

The project, profile, bridge, and golden image live in project `sandbox`;
the storage pool is daemon-global and is created in the next section by the
host admin. A restricted leasing identity cannot create the project, and a
restricted certificate scoped to it needs the project to exist first.

1. If project `sandbox` already exists, stop and report.
2. Create it:
   `incus project create sandbox --config restricted=true
   --config features.images=true --config features.networks=true
   --config features.profiles=true --config features.storage.volumes=true
   --config limits.virtual-machines=<derived cap>`
   Confirm flag spelling with `incus project create --help` on this host and
   record any deviation.
3. Verify with `incus project show sandbox` and record the output. Pass
   conditions: restricted on; per-project images, networks, profiles, and
   storage volumes on; `limits.virtual-machines` equals the derived cap.
   For any storage, network, or image restriction key this daemon exposes,
   record the value; if the output has no key expressing a restriction,
   record that plainly — the enforced boundary is then the project-scoped
   certificate plus the VM cap, and the card claims nothing stronger.
4. Record whether `limits.instances` is set; it counts containers and VMs
   together, so `limits.virtual-machines` is the operative cap.

## 5. Storage

Pool source criteria:

- Local block-backed filesystem: ext4, xfs, or btrfs. Not NFS, CIFS, FUSE,
  or NTFS.
- Free space covers the golden image, `max_concurrent` VM disks, and slack of
  at least 20% plus 10 GiB. Root filesystems below that threshold are out.
- Writable by the hypervisor daemon and its storage driver.

Steps:

1. Create the directory and set its ownership for the daemon.
2. Create the pool at daemon level (Incus pools are not project-scoped;
   `--project` on `incus storage create` only selects the source project
   view):
   `incus storage create sandbox dir source=<path>`
3. Compare `df` free space against `incus storage info sandbox`; record any
   material discrepancy and its resolution before continuing.

## 6. Sandbox profile (after the pool, before any init)

1. If profile `sandbox` exists in the project, stop and report.
2. Create and configure:
   `incus profile create sandbox --project sandbox`
   `incus profile set sandbox limits.cpu=<profile cpu> --project sandbox`
   `incus profile set sandbox limits.memory=<profile memory> --project sandbox`
   `incus profile device add sandbox root disk pool=sandbox size=<root disk size> --project sandbox`
   `incus profile device add sandbox eth0 nic network=sandbox-net --project sandbox`
   (the network is created in the next section; create the profile after the
   bridge exists, or add eth0 once the bridge exists).
3. Verify with `incus profile show sandbox --project sandbox`: limits, root
   device (pool and size), eth0 device present as configured. Record the shown
   values.

## 7. Network

Lease-time invariant: guests reach only the recorded smoke egress; canonical
guests, canonical services, LAN, and VPN are denied.

1. From inventory list every existing subnet: LAN, VPN, Docker bridges, Incus
   bridges and their guests.
2. Pick a sandbox subnet with zero overlap and verify the pick against that
   list explicitly.
3. Create the bridge inside the sandbox project:
   `incus network create sandbox-net ipv4.address=<gateway>/24 ipv4.nat=true
   --project sandbox` (adapt to the bridge size this daemon supports; confirm
   with `incus network create --help`).
4. Isolation rules (ACL) are created and attached at publish time (step 9),
   not before the build: during the build the bridge carries unrestricted
   egress for apt, pip, registry pulls, DNS, and DHCP, with the build instance
   as its only guest. Record the build window open/close times and the
   isolation-applied time.

## 8. Golden image build

Appendix A is the manifest. Set `base_image` from inventory. Steps:

1. Existence check: sandbox project, pool, bridge, profile, bridge
   ACL/firewall rules, in-project base alias, golden alias, build instance
   name. Any existing item stops the build: name it and report.
2. Copy the base image into the sandbox project:
   `incus image copy local:<source fingerprint> local: --target-project sandbox
   --alias <in-project alias>`
   (`--project` on image copy overrides the source project; destination is
   `--target-project`.) Record source and in-project fingerprints, the guest
   distro and matching Appendix A package set.
3. Initialize the build instance from the in-project copy with the profile
   named:
   `incus init <in-project alias> <build name> --project sandbox --profile sandbox`
   The root disk size comes from the profile; confirm it with
   `incus config show <build name> --project sandbox`.
4. Before first start, attach cloud-init:
   `incus config set <build name> cloud-init.user-data <user-data document> --project sandbox`
   (cloud-init consumes user-data on first start only). The user-data `runcmd`
   installs packages per guest distro, enables Docker, installs the Appendix A
   pip list, pulls the Appendix A images, runs the Appendix A sanitize
   commands, then powers off. Start the instance and wait for the stopped
   state.
   - Debian/Ubuntu: `docker-ce` is in Docker's apt repository; add the repo
     first (install `ca-certificates` and `curl`, install Docker's GPG key
     into `/etc/apt/keyrings`, write the signed-by repo line for the guest
     codename under `/etc/apt/sources.list.d/`), then `apt-get update` and
     install the Appendix A Debian/Ubuntu set. A bare `apt-get install
     docker-ce` on a stock image fails.
   - Fedora: install the Appendix A Fedora set with `dnf`. Arch: install the
     Appendix A Arch set with `pacman`.
   - Pip on every distro: these images enforce PEP 668, so install with
     `pip install --break-system-packages` (the golden image is a dedicated
     disposable environment) or into a recorded venv every later command
     activates. Pick one and record it.
5. Publish the stopped instance under the golden alias inside the sandbox
   project. Record the fingerprint. Delete the build instance.
6. Remove the in-project base copy now, before the lease proof, with both
   fingerprints already recorded; keep it only with a reason recorded in the
   card.
7. Apply lease-time isolation now, at publish: create the ACL
   (`incus network acl create <acl name>`; check `incus network acl --help`
   for project scoping on this daemon), set its rules to allow only the
   recorded egress (gateway DNS when needed) with default-deny egress, and
   attach it to the profile: `incus profile set sandbox
   security.acls=<acl name> --project sandbox` (plus default egress/ingress
   action keys as required by this daemon), or apply equivalent host firewall
   rules to the bridge. Verify with `incus profile show sandbox --project
   sandbox` and record the ACL's default action and allow rules.

## 9. Permissions and the leasing identity

Local socket access grants control of every project including canonical
guests. Scoped leasing uses exactly one of two identities, recorded in the
card:

1. Restricted TLS client certificate (preferred): the remote agent drives the
   Incus HTTPS API from its own machine through a configured remote; no SSH
   login on the host for hypervisor commands.
   - Host operator sets `core.https_address` to an address the agent can reach
     (for example the host's tailnet address with the HTTPS port) and scopes
     that port in the firewall to the agent's source or tailnet only.
   - The remote agent generates its keypair on its own machine, outside any
     card, and sends only the public certificate to the host operator.
   - Operator registers it:
     `incus config trust add-certificate <path-to-sandbox-lease.crt>
     --name audiobook-sandbox-lease --restricted --projects=sandbox`
     (confirm flags with `incus config trust add-certificate --help`).
   - Remote agent adds the remote using the mechanism its Incus client
     supports for per-remote client certificates (verify with
     `incus remote add --help` and client config help on the agent machine;
     current clients expose `--accept-certificate` and `--auth-type`, and
     keep client keypairs in per-remote or client configuration), trusting
     the daemon certificate only after out-of-band fingerprint verification.
   - Agent runs every hypervisor command through that remote and
     `--project sandbox`. Record remote name, server address, auth type,
     certificate name/fingerprint, and firewall scope; never key material.
   - SSH is used under this transport only as a jump path to reach a guest.
2. Operator via sudo: the host operator runs init/start/delete per lease; the
   card states scoped agent access is absent.

Role split: the local admin agent builds and publishes and registers the
remote agent's certificate (private key never reaches this host). The local
admin cannot perform the proof as that identity. Order: local admin creates
project, pool, bridge, profile, golden image, isolation; the remote agent's
certificate is registered before the lease proof; the remote agent then proves
the lease and the over-cap refusal through its own remote and reports back.
Under the sudo fallback the local operator runs the same proof steps.

Proof rules: init a lease from the golden image, start, stop, delete. Over-cap
proof: with a probe instance running and holding its slots, attempt `incus
init` of a second uniquely named instance as the same identity. Both outcomes
are accepted refusals, recorded with exact error text: (a) init refused with
the project's virtual-machine limit error; (b) daemon accepts init and refuses
at start — record the error, immediately destroy the second instance while the
probe still runs, and confirm its name absent from the instance list. A silent
success at init and start is a failed proof (cap not enforced). Record
identity, transport, probe and second names, refusing stage, and results.
Full-admin group membership for a general agent account on a host carrying
canonical guests requires a recorded reason.

## 10. Prove one lease cycle, then report

Run as the remote leasing agent through its remote and `--project sandbox`
(under the sudo fallback, by the host operator). Every command goes through
the chosen identity:

1. `incus init <golden alias> <probe> --project sandbox --profile sandbox`
2. Set the probe's `cloud-init.user-data` to a document carrying a fresh
   ephemeral public key under `ssh_authorized_keys` for the Appendix A SSH
   user (before first start).
3. Start the probe. SSH in through the host to the guest's address from
   `incus list` and verify: loopback Postgres and Redis answer on loopback
   ports; SSH host key files exist with mtime at or after this boot; SSH
   service is active; `/etc/machine-id` is populated. (Regeneration is
   asserted directly; the build's host keys were deleted before publish.)
4. From the host side, verify the same service ports refuse or time out from
   outside the guest.
5. While the probe still holds its slot, run the over-cap attempt from
   section 9; clean up the second instance per the recorded outcome.
6. Destroy the probe and confirm its absence from the instance list.

Report every Appendix B field to the sender. The sender writes them into that
host's card, sandbox section. Verify live state before writing; keep secrets
out.

## 11. Rollback on failure

Delete only what this procedure created, in reverse order: build instance,
in-project base copy, profile, sandbox bridge, ACL, then the sandbox pool,
then the project itself whenever this run created it and it is now empty.
Preexisting resources are left untouched. A failed build removes a project
this run created; a preexisting project is never modified or deleted.

Per-lease SSH keys arrive via cloud-init at lease initialization. The golden
image carries zero authorized_keys, zero SSH host keys (regenerated on first
boot), zero machine-id (regenerated on first boot), and zero cloud-init
instance state.

## Appendix A — Golden image manifest

```yaml
base_image: ""            # required: local VM image fingerprint/alias from inventory
golden_alias: audiobook-sandbox-base
root_disk_size: 20GiB     # explicit, carried by the profile root device
project: sandbox
pool: sandbox             # daemon-global pool name
bridge: sandbox-net
profile: sandbox
profile_cpu: 4            # static default; derive from inventory and record
profile_memory: 6GiB      # static default; derive from inventory and record
ssh_user: debian          # set to this image's cloud user (debian, ubuntu, fedora, arch, ...)

# Guest distro is chosen at inventory and recorded in the card. The image
# must support cloud-init user-data (package install, SSH key injection,
# runcmd). Pick the package set matching the guest /etc/os-release ID.
packages_debian_ubuntu:
  - docker-ce
  - git
  - python3
  - python3-venv
  - python3-pip
  - sudo
packages_fedora:
  - moby-engine
  - docker-cli
  - docker-compose
  - git
  - python3
  - python3-pip
  - sudo
packages_arch:
  - docker
  - docker-compose
  - git
  - python
  - python-pip
  - sudo

pip_packages:
  - httpx>=0.27
  - PyYAML>=6.0
  - fastapi>=0.115
  - uvicorn[standard]>=0.32
  - python-multipart>=0.0.9
  - psycopg[binary]>=3.2
  - psycopg-pool>=3.2
  - redis>=5.0
  - pytest>=8.0
  - jsonschema>=4.20
  - boto3>=1.34
  - psutil>=6.0
  - docker>=7.0
  - pymupdf
  - pillow
  - isbnlib
  - pytesseract
  - pyspellchecker

docker_images_pulled:
  - postgres:16
  - redis:7
  - minio/minio:latest
  - minio/mc:latest

# Guest cloud-init runcmd order, after installs and pulls: sanitize, then poweroff.
sanitize_runcmd:
  - truncate -s 0 /etc/machine-id
  - rm -f /var/lib/dbus/machine-id
  - rm -f /etc/ssh/ssh_host_*
  - find /home /root -name authorized_keys -delete
  - cloud-init clean --logs
  - apt-get clean || dnf clean all || pacman -Scc --noconfirm || true
  - rm -rf /root/.cache /home/*/.cache
```

## Appendix B — Report-back card fields

Report every field after building or materially changing the pool. Verify live
state before writing any value; keep secrets out.

- Host alias and SSH/tailnet address; these fields form the sandbox section of
  that host's one card
- Hypervisor and version, QEMU version, daemon socket path
- Operator access before build: groups, sudo or direct hypervisor access,
  socket path used
- Nested KVM: parameter name and value at inventory time
- Memory basis: `MemAvailable`, itemized measured reserves (inference RSS,
  containers, host reserve, canonical guests)
- Storage: pool name, source path, filesystem type, free space by `df` and by
  `incus storage info`, discrepancy resolution if any
- Profile: vCPU cap, memory cap, root disk size and pool as shown, eth0 network
  and attached ACL as shown
- Derived cap: each bound's substituted inputs, reserves, measured or planning
  per-VM overhead, arithmetic, resulting `max_concurrent`
- Golden image: alias, fingerprint, source base fingerprint and date,
  in-project base copy fingerprint/alias and kept-or-removed, build date,
  guest distro, pip install mode, manifest deviations
- Permissions: project name, `features.*` applied, `limits.virtual-machines`
  value, `limits.instances` state, project show output summary, scoped
  identity and transport (certificate name/fingerprint and remote address, or
  sudo operator), lease proof result, over-cap attempt with the probe running
  (second instance name, which stage refused, exact error text, second name
  confirmed absent afterward), dates
- Isolation: bridge name, subnet, ACL name and default action, allow rules
  (recorded egress), attachment verified on profile eth0, negative-test result
  from inside the probe and host-side port test result, date
- Build egress: sequencing used (unrestricted build window), window open/close
  times, isolation-applied time, only-build-instance-on-bridge confirmation
- Canonical neighbours at inventory: guests and networks unreachable from
  sandbox guests
- Last proved lease cycle: verified date, probe name, loopback results,
  host-key result, machine-id result, host-side negative result, deletion
  confirmed
