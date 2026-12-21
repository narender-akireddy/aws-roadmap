# IAM - who is allowed to do what

IAM is the front desk of AWS. Every API call you make, AWS first asks:
who is this, and are they allowed to do this thing to this resource?
Users, groups, roles, and policies are just the pieces that answer
that question.

The analogy I keep in my head: a user is a person with a badge. A
group is a team - put the person on the team and they get the team's
permissions. A policy is a page in the rulebook: "developers may read
the models bucket", "nobody may delete objects, ever". A role is a
badge nobody owns permanently - a service or a pod borrows it for a
while. That last one is what IRSA does in my Terraform project: the
inference pod borrows a role that can read one S3 bucket, and nothing
else in the cluster can borrow it.

## How a decision gets made

Three outcomes, checked in this order:

1. **Explicit deny** - any policy statement with `Effect: Deny` that
   matches the action and resource. One Deny anywhere ends the
   conversation, no matter how many Allows also match.
2. **Allow** - at least one matching Allow, and no Deny.
3. **Implicit deny** - nothing matched. This is the default state of
   the world. A brand-new user with no policies can do nothing.

Policy order does not matter. AWS reads all of them. The lab proves
this with a test that flips the policy list around and gets the same
answers.

## The lab

`iam_lab.py` does two things:

- `evaluate(policies, action, resource)` - the decision logic above,
  in plain Python, with wildcard matching on actions and resources.
- `build_lab()` - creates a group, a user in it, three policies, and
  a role with an IRSA-style trust policy, using moto to fake the IAM
  API. It then reads the group's policies back and evaluates a few
  requests against them.

The setup is rigged on purpose: one policy allows `s3:*` on the
models bucket, another denies `s3:DeleteObject` everywhere. So a
delete request matches an Allow *and* a Deny - and the Deny wins.
That is the single most-tested IAM fact in interviews, so it is the
first test in the file.

```
$ python iam_lab.py
action               resource                                      decision
-------------------------------------------------------------------------------------
s3:GetObject         arn:aws:s3:::models/v1/weights.bin            allow
s3:PutObject         arn:aws:s3:::models/v1/weights.bin            allow
s3:DeleteObject      arn:aws:s3:::models/v1/weights.bin            explicit_deny
s3:GetObject         arn:aws:s3:::someone-elses-bucket/x           implicit_deny
ec2:RunInstances     *                                             implicit_deny
```

## Run it

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python iam_lab.py
.venv/bin/python -m pytest -q
```

## What was not run

moto simulates the IAM API; it does not enforce policies on real S3
calls the way AWS does, which is exactly why the decision logic lives
in `evaluate()` where I can test it directly. To see the real thing,
create the same group and policies in an AWS account (IAM itself is
free) and try `aws s3 rm` on a test bucket as that user - the delete
comes back `AccessDenied` even though `s3:*` is allowed.
