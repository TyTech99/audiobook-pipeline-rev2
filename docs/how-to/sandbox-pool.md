# Build a sandbox VM pool on a host

You are the agent running locally on the target host. This document is
your complete instruction set: the image manifest is Appendix A and the
report-back fields are Appendix B, both below. Complete the steps in
order and report the Appendix B values to the sender at the end.

Purpose: agents need a disposable place to run tests and smoke checks.
Sandbox guests run in their own Incus project, pool, bridge, and profile,
isolated from the canonical workloads already on the host. A sandbox
guest's whole lifecycle is init, start, test, destroy.

## Preconditions — check these first

All five must hold before inventory begins:

1. Linux with hardware virtualization: `svm` (AMD) or `vmx` (Intel) in
   `/proc/cpuinfo`, with KVM usable by the hypervisor.
2. An initialized Incus daemon answering to `incus info`. Record the
   socket path for this install type (deb and snap installs differ).
3. Root or sudo access on the host for the one-time setup.
4. Operator access established and recorded: `id` groups, whether
   `incus info` works without sudo or only with sudo, socket path used.
5. Enough authority to create the project, pool, bridge, and profile in
   the next sections, through the access path recorded in item 4.

Storage choice happens during inventory (next section): filesystem type
and free space for a candidate path are inventory measurements.

## Inventory

Record each item with its exact command output:

- OS, kernel, CPU count, virtualization flag, nested KVM parameter value.
- `MemAvailable` from `/proc/meminfo` (the `available` column of
  `free -h` carries the same meaning).
- Free disk on `/` and on each candidate storage path, with filesystem
  type and source from `findmnt -T <path>`.
- Existing guests with vCPU, RAM, and disk allocations.
- Existing networks and subnets: LAN, VPN, Docker bridges, Incus bridges,
  and the guests attached to each. Name canonical guests and networks
  from the live listing and the host's existing card.
- Storage pools and images, with fingerprints.
- Measured memory consumers to reserve against: local inference process
  RSS (`ps`), container totals (`docker stats`), host reserve.
- Operator access facts from the precondition check.

## Parameters

Derive every value from inventory and record inputs, reserves, and
arithmetic in the card. Static defaults from Appendix A: project
`sandbox`, pool `sandbox`, golden alias `audiobook-sandbox-base`, root
disk size from the manifest. Measured at inventory: host alias,
hypervisor version and socket, storage source, bridge subnet, profile
CPU/memory limits.

### Deriving max concurrent

Compute three bounds and take the smallest:

- Memory: `floor((MemAvailable - reserves) / (VM RAM + per-VM overhead))`.
  Itemize reserves by measured consumer (inference process RSS,
  containers, host reserve, canonical guests). Measure per-VM overhead
  from a probe VM's host-side QEMU RSS; until measured, carry a planning
  overhead recorded in the card and re-derive after the probe.
- Disk: `floor((pool free space - reserve) / expected used per VM)`,
  using measured golden-image usage plus test-data slack.
- CPU: `floor((usable vCPU - reserves) / VM vCPU)`, with any overcommit
  recorded as a decision.

In the card, show each bound with its substituted measured numbers and
result, and state the resulting cap.

## Sandbox project setup (host admin, before Storage)

The pool, bridge, profile, and golden image all live inside one sandbox
project, so the project is created first — by the host admin using the
admin's own access (local socket or sudo). A restricted leasing identity
cannot create it, and a restricted certificate scoped to the project
needs the project to exist before registration. Steps:

1. Existence check: if a project with the sandbox name already exists,
   stop and report. This procedure creates it or leaves it alone.
2. Create it with the derived cap and the features this design needs
   (per-project images and networks, because the golden image and bridge
   live inside it):
   `incus project create sandbox --config restricted=true
   --config features.images=true --config features.networks=true
   --config limits.virtual-machines=<derived cap>`.
   Confirm flag spelling against `incus project create --help` on this
   host's daemon version and record any deviation in the card.
3. Verify the finished project with `incus project show sandbox` and
   record the exact output values in the card. Concrete pass conditions:
   restricted mode on, per-project images and networks on,
   `limits.virtual-machines` equal to the derived cap, and — for every
   storage-pool, network, or image restriction key this daemon version
   actually exposes — values naming only the sandbox pool, sandbox
   bridge, and golden image. If the show output carries no keys
   expressing a given restriction, record that plainly: the enforced
   boundary on this daemon is then the project-scoped certificate plus
   the VM cap alone, and the card claims nothing stronger. A restriction
   the show output cannot demonstrate does not exist for this build.
4. Only after the project exists do the Storage, Network, and Golden
   image sections create anything, and only inside it.

## Storage

Choose the pool source by these criteria:

- Local block-backed filesystem: ext4, xfs, or btrfs. Network and
  exchanged filesystems (NFS, CIFS, FUSE, NTFS) fall outside the criteria.
- Free space covers the golden image, `max_concurrent` VM disks, and
  slack of at least 20% plus 10 GiB. Root filesystems below that threshold
  fall outside the criteria.
- Writable by the hypervisor daemon and its storage driver.

Create the directory, owned for the daemon, then create the pool inside
the sandbox project. Compare `df` free space with the hypervisor's pool
report (`incus storage info`); record any material discrepancy and its
resolution before building further.

## Network

Lease-time guests reach the recorded smoke egress and have those paths
denied: canonical guests, canonical services, LAN, VPN.

1. List every existing subnet from inventory: LAN, VPN, Docker bridges,
   Incus bridges and their guests.
2. Pick a sandbox subnet with zero overlap against that list. Verify the
   pick against the list explicitly.
3. Create the bridge on that subnet inside the sandbox project.
4. Enforce lease-time isolation with an Incus network ACL or host
   firewall rules on the bridge: allow the recorded egress (the bridge
   gateway resolver counts when guests need DNS), deny canonical
   subnets and services. A created ACL does nothing until attached:
   set it on the sandbox profile's NIC device (`security.acls=<acl name>`
   on the profile's eth0 device, verified with the device config shown
   back), or attach the equivalent firewall rules to the bridge. Record
   the ACL's default egress action alongside its allow rules; the
   expected lease-time posture is default-deny egress with only the
   recorded destinations allowed.
5. Prove isolation with a negative test from inside a probe guest:
   canonical addresses and ports time out or refuse. Record the result.

Build sequencing: create the bridge with isolation rules applied only
after the golden image publishes. During the build window the bridge
carries unrestricted egress for apt, pip, registry pulls, DNS, and DHCP,
with the build instance as its only guest. At publish, apply the
lease-time rules and run the negative test. Record window open/close
times and the isolation-applied time in the card.

## Sandbox profile setup (after the bridge, before any init)

Lease clones inherit their root disk size, NIC, and limits from the
profile, so the profile is created explicitly here — after the bridge
exists for its NIC device, and before the golden build or any lease init:

1. Existence check: if a profile with the sandbox name already exists in
   the project, stop and report.
2. Create it: `incus profile create sandbox --project sandbox`.
3. Set the limits from the derived parameters:
   `incus profile set sandbox limits.cpu=<profile cpu> --project sandbox`
   and `incus profile set sandbox limits.memory=<profile memory>
   --project sandbox` (values from Appendix A, adjusted by inventory).
4. Add the root disk device with the manifest's explicit size on the
   sandbox pool: `incus profile device add sandbox root disk
   pool=sandbox size=<root disk size> --project sandbox`.
5. Add the NIC device on the sandbox bridge:
   `incus profile device add sandbox eth0 nic network=sandbox-net
   --project sandbox`. The network ACL from the Network section attaches
   to this eth0 device.
6. Verify with `incus profile show sandbox --project sandbox`: limits,
   root device (pool and size), and eth0 device (bridge, and ACL when
   applied) all present as configured. Record the shown values.

## Permissions and the leasing identity

Local socket access grants control of every project on the host,
canonical guests included. Scoped leasing therefore uses exactly one of
two identities, recorded in the card:

1. Restricted TLS client certificate (preferred): the agent drives the
   Incus HTTPS API directly from its own machine through a configured
   remote; hypervisor commands never go through an SSH login on the host
   under this transport. Setup, in order: the host operator sets
   `core.https_address` to an address the agent can reach (the host's
   tailnet or LAN address and port, for example `<host-address>:8443`)
   and scopes that port in the firewall to the agent's source or tailnet
   only. The agent generates its keypair on its own machine (for example
   `~/.config/incus-sandbox/sandbox-lease.key` and
   `~/.config/incus-sandbox/sandbox-lease.crt`, outside any card). The
   operator registers the certificate with the full command
   `incus config trust add-certificate <path-to-sandbox-lease.crt>
   --name audiobook-sandbox-lease --restricted --projects=sandbox`
   (confirm flag spelling with `incus help` on that host). The agent adds
   the remote through the mechanism its own Incus client version supports
   for per-remote client certificates — verified against
   `incus remote add --help` and the client config help on the agent
   machine (current clients expose `--accept-certificate` and
   `--auth-type` on remote add and keep client keypairs in per-remote or
   client configuration) — trusts the daemon's server certificate on
   first connection only after verifying its fingerprint out-of-band, and
   records the resulting remote configuration (remote name, server
   address, auth type, client certificate fingerprint) for the card. The
   agent runs every hypervisor command through that remote and
   `--project sandbox`. The card records the
   certificate name/fingerprint, server address, and firewall scope;
   key material stays off the card. SSH is used under this transport
   only as the jump path to reach a guest.
2. Operator via sudo: the host operator runs init/start/delete commands
   per lease. The card states that scoped agent access is absent.

Role split and handoff: the local admin agent builds and publishes, and
registers the remote leasing agent's certificate — the remote agent
generates its keypair on its own machine and sends only the public
certificate to the host; the private key never reaches this host. The
local admin therefore cannot perform the proving steps as that identity.
Order of operations: local admin creates the project, pool, bridge,
profile, and golden image; the certificate registers whenever the remote
agent is ready, and always before the lease proof; the remote agent then
performs the lease proof and the over-cap refusal through its own remote,
as its own identity, and reports those results back. Under the sudo
fallback the local operator performs the same proof steps.

Project configuration:

- Pool, bridge, profile, golden image, and build instance all live in
  the sandbox project.
- `limits.virtual-machines` carries the derived cap. Record whether
  `limits.instances` is also set; that limit counts containers and VMs
  together, so the VM limit is the operative sandbox cap.
- Storage restricted to the sandbox pool, networking to the sandbox
  bridge, images to the golden image where the daemon supports it.

Proof runs through the chosen identity and transport: init a lease from
the golden image, start, stop, and delete it; then the over-cap proof —
with a probe instance running and holding the slot(s), attempt to init a
second, uniquely named instance as the same identity. Two outcomes both
count as the expected refusal, recorded with the exact error text: the
init itself is refused with the project's virtual-machine limit error;
or the daemon accepts the init and refuses at start — in that case record
the error text, destroy the second instance immediately (before the
probe is stopped or deleted), and confirm its name absent from the
instance list. A silent success at both init and start is a failed proof
and means the cap is not enforced. Record identity, transport, probe and
second names, which stage refused, and both results. Full-admin
group membership for a general agent account requires a recorded reason
on a host carrying canonical guests.

## Golden image build

Appendix A is the manifest: base image, golden alias, explicit root disk
size, apt packages, pip packages, pulled Docker images, SSH user, and
the sanitize command list. Set `base_image` from inventory. Steps:

1. Existence check: sandbox project, pool, bridge, profile, bridge
   ACL/firewall rules, in-project base alias, golden alias, build
   instance name. Any existing item stops the build; name it and report.
2. Copy the base image into the sandbox project with the target-project
   flag (`--project` on image copy overrides the source project, so it
   must not be used here):
   `incus image copy local:<source fingerprint> local:
   --target-project sandbox --alias <in-project alias>`.
   Record source and in-project fingerprints,
   the guest distro chosen at inventory, and the Appendix A package set
   matching it. A restricted project initializes only from images inside
   itself.
Commands below abbreviate the transport: every `incus` invocation runs
through the chosen identity — `incus --remote <remote> --project sandbox`
for the TLS identity, `sudo incus --project sandbox` for the operator
fallback, the host operator's own local access for the build itself.
Verify the effective remote, project, and profile on each command with
the listing/config output before starting anything.

3. Initialize the build instance from the in-project copy with the
   profile named explicitly:
   `incus init <in-project alias> <build name> --project sandbox
   --profile sandbox`. Confirm the instance shows the sandbox profile
   and the sandbox bridge device, and set its root disk size explicitly
   rather than inheriting the image default.
4. Attach cloud-init before first start: set the build instance's
   `cloud-init.user-data` config key to the generated user-data document
   (`incus config set <build name> cloud-init.user-data <document>`),
   then start the instance. The key must be set before first boot —
   cloud-init consumes user-data on first start only, so setting it on a
   running guest changes nothing. The document's `runcmd` installs
   packages per guest distro, enables Docker, installs the Appendix A pip
   list, pulls Appendix A images, runs the Appendix A sanitize commands,
   and powers off.
   - Debian/Ubuntu: `docker-ce` lives in Docker's own apt repository,
     so first add that repository (install `ca-certificates` and
     `curl`, install Docker's GPG key into `/etc/apt/keyrings`, write the
     signed-by repo line for the guest codename under
     `/etc/apt/sources.list.d/`), then `apt-get update` and install the
     Appendix A Debian/Ubuntu set. A bare `apt-get install docker-ce`
     on a stock cloud image fails and proves the repo step was skipped.
   - Fedora: install the Appendix A Fedora set with `dnf`.
     Arch: install the Appendix A Arch set with `pacman`.
   - Pip on every distro: these images enforce PEP 668 externally
     managed environments, so install the Appendix A list with
     `pip install --break-system-packages` (the golden image is a
     disposable, dedicated environment by design) or into a recorded
     venv that every later command activates. Pick one, record it.
   - Then enable Docker, pull the Appendix A images, sanitize, power off.
   Start the instance and wait for the stopped state.
5. Publish the stopped instance under the golden alias inside the
   sandbox project. Record the fingerprint. Delete the build instance.
6. Remove the in-project base copy immediately after publish — before
   the lease proof — with both fingerprints already recorded; keep it
   only with a reason recorded in the card. Removal timing is safe here
   because the lease proof initializes from the golden alias only.

Rollback on failure at any step: delete what this procedure created, in
reverse order — build instance, in-project base copy and other scoped
resources created by this run, then the sandbox project itself whenever
this run created it during setup and it stands empty after the scoped
resources are gone. A failed build therefore deletes a project this run
created earlier; a pre-existing project is left untouched, always.

Per-lease SSH keys arrive through cloud-init at lease initialization.
The golden image carries zero authorized_keys (sanitize step in
Appendix A), zero SSH host keys (regenerated by the guest on first
boot), zero machine-id (regenerated on first boot), and zero cloud-init
instance state.

## Lease access for a remote agent

With the TLS identity, the remote agent drives the Incus HTTPS API
directly from its own machine through its configured remote and
`--project sandbox`; no SSH-to-host login is used for hypervisor
commands. With the sudo fallback, the host operator runs those commands
on the host. Guest access is SSH in both cases: through the host as a
jump to the guest's sandbox-bridge address from the instance listing.
Stock cloud images have no Incus agent, so SSH is the guest path.

Probe inside the guest: loopback services answer on loopback ports, SSH
host keys exist with modification times at or after this boot, the SSH
service is active, and `/etc/machine-id` is populated. Regeneration is
asserted directly; the probe compares against nothing recorded at build
time, because sanitize deletes the build's host keys before publish.
Probe from the host side: the same service ports refuse or time out from
outside the guest. Record both results.

## Prove one lease cycle, then report

Performed by the remote leasing agent as its own restricted identity
through its remote (under the sudo fallback, by the host operator):
every command shown through the chosen remote/project, starting with
`incus init <golden alias> <probe>
--project sandbox --profile sandbox`, set the probe's
`cloud-init.user-data` config key to a document carrying the fresh
ephemeral key under `ssh_authorized_keys` for the Appendix A SSH user —
before first start, like the build — then start, run the loopback,
host-key, and machine-id probes, and run the network negative test.
While that probe is still running and holding its slot, attempt
`incus init` of a second, uniquely named instance as the same identity.
An init refusal with the project virtual-machine limit error is the
expected result. An accepted init with a refusal at start is also the
expected result, recorded with its error text: destroy the second
instance immediately, while the probe is still running, and confirm its
name absent from the list. Only then destroy the probe and confirm its
absence from the hypervisor's list.

Report every Appendix B field to the sender. The sender records them in
that host's one card, sandbox section included. Verify live state before
writing any value; keep secrets out of the card.

## Appendix A — Golden image manifest

```yaml
base_image: ""            # required: local VM image fingerprint/alias, distro chosen at inventory
golden_alias: audiobook-sandbox-base
root_disk_size: 20GiB     # explicit value, set on the build instance
project: sandbox
pool: sandbox
bridge: sandbox-net
profile: sandbox
profile_cpu: 4            # packet default; derive from inventory, record in card
profile_memory: 6GiB      # packet default; derive from inventory, record in card
ssh_user: debian          # example default; set to this image's cloud user (debian, ubuntu, fedora, arch, ...)

# Guest distro is chosen at inventory and recorded in the card. The image
# must support cloud-init user-data (package install, SSH key injection,
# runcmd); any mainstream cloud image qualifies (Debian, Ubuntu, Fedora,
# Arch). Pick the matching set by the guest /etc/os-release ID.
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

# Guest cloud-init runcmd, in order, after installs and pulls.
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

Report every field below to the sender after building or materially
changing the pool. Verify live state before writing any value; keep
secrets out.

- Host alias and SSH/tailnet address; one card per host, these fields form
  that card's sandbox section
- Hypervisor and version, QEMU version; daemon socket path
- Operator access before build: groups, sudo or direct hypervisor access,
  socket path used
- Nested KVM: parameter name and value at inventory time
- Memory basis: `MemAvailable` value, itemized measured reserves
  (inference process RSS, containers, host reserve, canonical guests)
- Storage: pool name, source path, filesystem type, free space by `df`
  and by hypervisor pool report, discrepancy resolution if any
- Network: bridge name, subnet, recorded egress, isolation mechanism,
  negative-test result and date
- Profile: vCPU cap, memory cap, explicit root disk size
- Derived cap: every bound's substituted inputs, reserves, measured or
  planning per-VM overhead, arithmetic, and resulting `max_concurrent`
- Golden image: alias, fingerprint, source base fingerprint and date,
  in-project base copy fingerprint/alias and kept-or-removed, build date,
  manifest deviations
- Permissions: project name, `limits.virtual-machines` value,
  `limits.instances` state, scoped identity and transport (TLS certificate
  name/fingerprint and remote address, or sudo operator), all-resources-
  in-project confirmation, lease proof result, over-cap attempt with the
  probe running (second instance name, expected project VM-limit refusal,
  second name confirmed absent afterward) and dates
- Build egress: sequencing used, window open/close times,
  isolation-applied time, only-build-instance-on-bridge confirmation
- Canonical neighbours at inventory: guests and networks unreachable from
  sandbox guests
- Last proved lease cycle: verified date, probe name, loopback result,
  host-key result, host-side negative result, deletion confirmed
