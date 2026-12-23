# EC2 - renting a computer by the second

EC2 is renting a computer. The AMI is the disk image it boots from,
the instance type is how big the machine is (t3.micro is a small
burstable box, fine for learning), and the hourly meter runs while
it is up. I have mostly met EC2 sideways so far - as the nodes under
the EKS cluster in my
[aws-ai-infrastructure-terraform](https://github.com/narendarcareer-netizen/aws-ai-infrastructure-terraform)
project, where a launch template I did not write picked the shape.
This day is running one directly and owning the recipe.

## The two ideas that matter

**The launch template is the recipe, and it is versioned.** AMI,
instance type, key pair, security group, user data, metadata
options - all in one named template. The lab creates version 1 as a
t3.micro, then version 2 as a t3.small and makes v2 the default.
Version 1 does not change, and an instance already running from v1
keeps its shape. That is the same reason I would rather change a
template and roll instances than SSH in and hand-edit a box: the
next instance comes up identical, and "what changed?" is a diff.

User data is the script that runs once, as root, on first boot.
Here it installs Java 17, so the instance arrives as a Java box
instead of a blank machine I have to set up by hand. It runs once -
editing it later does nothing to a running instance, which catches
people who expect it to behave like a config file.

**Stop is not terminate.** Stop keeps the EBS root volume and the
private IP, releases the public IP (you get a different one on
start), and wipes anything on instance-store disks. Terminate
deletes the instance and, by default, its root volume too. The lab
stop/starts the instance and watches exactly that: public IP gone
while stopped, a new one after start, private IP unchanged. If
something needs a stable public address, that is what an Elastic IP
is for. A separate data volume survives terminate, which the last
test proves - data you care about does not belong only on the root
disk.

Two smaller things baked into the template:

- **Security group**: SSH (22) only from my IP as a /32, the app
  port (8080) only from inside the VPC. Groups start closed and you
  open holes; there is no deny rule. Opening 22 to 0.0.0.0/0 is the
  classic first-week mistake and bots find it within minutes.
- **IMDSv2 required** (`HttpTokens: required`). The instance
  metadata endpoint at 169.254.169.254 hands IAM role credentials
  to anything on the box that asks. Requiring a session token
  blocks the plain-GET request an SSRF bug would make - that is how
  the Capital One breach got credentials. One line in the template.

## The lab

`ec2_lab.py` has two plain-Python pieces and the moto build:

- `allows(rules, port, source_ip)` - the security-group check:
  default deny, a rule is a port range plus a CIDR.
- `what_survives(action)` - the reboot / stop-start / terminate
  table for root volume, instance store, and the three kinds of IP.
- `build_lab()` - VPC, subnet, security group, key pair, launch
  template v1 -> v2, launch from the default, attach a separate
  10 GB gp3 volume, then stop and start the instance and read back
  what moved.

```
$ python ec2_lab.py
launched i-d96edb4eb9d31d9eb as t3.small (template v2 is the default, v1 was t3.micro)
public IP:  54.214.201.48 -> stopped: None -> started: 54.214.16.249
private IP: 10.219.233.59 -> 10.219.233.59 (unchanged)

  SSH from my IP                   port 22    -> True
  SSH from a stranger              port 22    -> False
  app port from inside the VPC     port 8080  -> True
  app port from the internet       port 8080  -> False
```

(IDs and IPs are moto's inventions and change every run. One moto
quirk: it does not assign the private IP from my subnet's range the
way real AWS does - it just keeps it stable across stop/start,
which is the behavior the test pins.)

## Run it

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python ec2_lab.py
.venv/bin/python -m pytest -q
```

## What was not run

moto fakes the EC2 API, so no machine actually booted, the user
data script never executed, and nothing here has touched a real AWS
account. In a real account the same shape is:

```
aws ec2 create-launch-template --launch-template-name java-app \
  --launch-template-data file://template.json
aws ec2 run-instances --launch-template LaunchTemplateName=java-app,Version='$Default'
aws ec2 stop-instances --instance-ids i-...
aws ec2 start-instances --instance-ids i-...
aws ec2 terminate-instances --instance-ids i-...
```

with my real IP in place of the 203.0.113.10 documentation address.
A t3.micro is free-tier eligible for the first year of an account
(750 hours a month), but a stopped instance still bills for its EBS
volume, and an unattached Elastic IP bills too - terminate what you
are done with. What moto cannot show: user data actually running,
SSH connecting, or the metadata endpoint answering. Those need the
real account.
