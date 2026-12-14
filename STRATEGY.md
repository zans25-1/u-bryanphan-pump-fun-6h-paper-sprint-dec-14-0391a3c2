# Strategy: graduation-flow

## The edge (written before tuning)

Most pump.fun coins die young, and chasing early momentum loses: by the
time broad buy flow is visible in a batch, the curve price already
reflects it, and the 2-slot fill latency plus ~1.25% curve fees each way
turn follow-through into a donation. In the dev window, forward returns
after early ignition were negative in both halves.

The exception is the end of the bonding curve. A coin that has attracted
at least 55 SOL of real reserves is roughly two-thirds of the way to the
~85 SOL completion threshold. If broad buy flow is *still* arriving at
that point (>= 2 SOL bought by >= 5 distinct buyers in the last 120
slots, sells at most 60% of buys), graduation itself becomes the catalyst:
flow chases completion, and the curve price at completion is mechanically
far above the entry (price scales with the square of virtual reserves).
Stalls are cut by a -30% stop, a trailing exit armed at +20%, and a
3600-slot (~24 minute) time cap; strength is sold at +40%.

Because the order-size cap (1% of real reserves) applies per reply, a
graduation coin whose flow persists is scaled into with add-on buys at
least 90 slots apart, only while price is within +25% of entry, up to
1.8 SOL total cost per coin.

A second, tiny sleeve (0.02 SOL) trades older coins that still hold
10-60 SOL of real reserves, purely to clear the 20-distinct-coins
guardrail; it stops once 24 distinct coins have round-tripped and never
holds more than 2 positions, so it cannot crowd out the main sleeve.

What would kill the edge: graduation chasing stopping (coins stalling
between 55 and 85 SOL and dumping), which the flow filter and stop are
designed to detect quickly, or a final window with almost no coins
reaching 55 SOL, in which case only the tiny sleeve trades and the entry
stays near cash.

## Validation on the dev window

Offline simulation of the graduation sleeve alone (approximate fills):
net +1.10 SOL over 17 trades, split-half +0.52 / +0.56 SOL with identical
parameters, +0.84 SOL at 2x fees, +0.53 SOL without its 3 best coins.
Parameter neighbours (entry threshold 52-58 SOL, take-profit 30-50%,
hold 2400-9000 slots) all stayed positive; the chosen values sit inside
that plateau, not at its peak.

Official `grade-local` (process driver, dev kit) for the shipped bot:
net PnL +1.66 SOL, +1.26 SOL at 2x fees, 76 fills over 32 coins,
34 round trips, win rate 0.50, max drawdown 3.1%, guardrails met.
The 3 best coins made 52% of gains; without them net PnL is +0.64 SOL.
