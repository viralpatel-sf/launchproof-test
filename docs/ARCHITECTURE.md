# Diagrams

A person icon marks where someone decides or starts an action.

## Architecture

![Architecture](images/launchproof-architecture.png)

## Business process

![Business process](images/launchproof-process.png)

## How the check decides

![How the check decides](images/launchproof-check-rules.png)

## AWS access

![AWS access](images/launchproof-access.png)

The pass or fail result comes from fixed rules, not AI. The optional Bedrock text only explains it.

The deal stage changes only after the deal owner approves. The revenue ID and revenue share are written only when a person runs setup or comments the share.

The check blocks a merge only when it is a required check in the repository settings.
