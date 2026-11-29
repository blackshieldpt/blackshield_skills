---- MODULE Toy ----
EXTENDS Naturals
VARIABLE x
Init == x = 0
Inc == x < 3 /\ x' = x + 1
Done == x = 3 /\ UNCHANGED x
Next == Inc \/ Done
Bounded == x <= 3
Small == x <= 2
====
