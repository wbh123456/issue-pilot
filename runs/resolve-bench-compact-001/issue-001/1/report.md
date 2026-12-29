# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
GET /auth/me with an old token returns 500

## Evidence
source_sha256: 3f5178f6b1b995ad346985a02967c3e36896103eae05dc97eb06de83b6922c13
target tests/_resolver/test_repro.py::test_expired_token_returns_401_not_500: GET /auth/me with an old (expired) token returns 500 instead of rejecting it with 401. The public API contract treats expired credentials as unauthenticated.

## Patch
Changed paths: app/auth.py
Patch sha256: febce8d64025783d1c093532ee8372242979d06d4a65fb7ef4df45b9a418d8e0

## Verification
PASS / VERIFIED

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the autonomous public view. It is not an independent RESOLVED score.
