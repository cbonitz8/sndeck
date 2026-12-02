----------------------------- MODULE LockQueue -----------------------------
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS Agents, None, FlockMutex, CheckNamesHold, AcquireSeesBreak, FixedPaned, HandSteals,
          BoundHandSteals, StuckSteals, MaxDeaths, Limited

ASSUME /\ None \notin Agents
       /\ FlockMutex \in BOOLEAN
       /\ CheckNamesHold \in BOOLEAN
       /\ AcquireSeesBreak \in BOOLEAN
       /\ FixedPaned = None \/ FixedPaned \subseteq Agents
       /\ HandSteals \in BOOLEAN
       /\ BoundHandSteals \in BOOLEAN
       /\ StuckSteals \in BOOLEAN
       /\ MaxDeaths \in 0..1
       /\ Limited \subseteq Agents

VARIABLES
  pc, sess, sawDead, paned,
  inbox, stealMsg,
  queue, holder, meta, pidOK, checking, tickFor, cause, grantedSince,
  watchers, exitHeld, exitFree, mutex,
  deaths, watcherDeaths, handSteals

agentVars == <<pc, sess, sawDead, paned>>
stateVars == <<queue, holder, meta, pidOK, checking, tickFor, cause, grantedSince>>
procVars  == <<watchers, exitHeld, exitFree, mutex, watcherDeaths>>
fvars == <<agentVars, inbox, stealMsg, stateVars, procVars, deaths>>
vars == <<fvars, handSteals>>

Waiting  == {"joined", "waiting", "cutoff"}
PcValues == Waiting \cup {"out", "holding", "leaving", "releasing", "dead"}
Sessions == {"working", "idle", "blocked", "gone"}
Observations == {"working", "idle", "blocked", "gone", "unknown"}

Elems(s) == {s[i] : i \in 1..Len(s)}
Pos(s, x) == CHOOSE i \in 1..Len(s) : s[i] = x
Remove(s, x) == SelectSeq(s, LAMBDA y : y # x)

Obs(a) == IF ~paned[a] THEN "unknown" ELSE sess[a]

Pending(a) == inbox[a] # <<>>
InboxEmpty == stealMsg = None /\ \A a \in Agents : ~Pending(a)
Applies(a, v) == Pending(a) /\ Head(inbox[a]) = v /\ inbox'[a] = Tail(inbox[a])
Post(a, v) == inbox' = [inbox EXCEPT ![a] = Append(@, v)]
Consume(a) == inbox' = [inbox EXCEPT ![a] = Tail(@)]

Involved(a) == a = holder \/ a \in Elems(queue) \/ Pending(a) \/ pc[a] # "out"

PostingWaiterAlive(a, laterMsgs) ==
  /\ pc[a] \in {"joined", "waiting"}
  /\ ~\E i \in 1..Len(laterMsgs) : laterMsgs[i] = "join"

TypeOK ==
  /\ pc \in [Agents -> PcValues]
  /\ sess \in [Agents -> Sessions]
  /\ sawDead \in [Agents -> BOOLEAN]
  /\ paned \in [Agents -> BOOLEAN]
  /\ inbox \in [Agents -> Seq({"join", "leave"})]
  /\ stealMsg \in Agents \cup {None}
  /\ queue \in Seq(Agents)
  /\ holder \in Agents \cup {None}
  /\ meta \in Agents \cup {None}
  /\ pidOK \in [Agents -> BOOLEAN]
  /\ checking \in Agents \cup {None}
  /\ tickFor \in Agents \cup {None}
  /\ cause \in {"none", "steal"} \cup Observations
  /\ grantedSince \in [Agents -> BOOLEAN]
  /\ watchers \in Nat
  /\ exitHeld \in BOOLEAN
  /\ exitFree \in Nat
  /\ mutex \in {"free", "live", "dead"}
  /\ deaths \in 0..1
  /\ watcherDeaths \in 0..1
  /\ handSteals \in 0..1

Init ==
  /\ pc = [a \in Agents |-> "out"]
  /\ sess = [a \in Agents |-> "working"]
  /\ sawDead = [a \in Agents |-> FALSE]
  /\ IF FixedPaned = None
       THEN paned \in [Agents -> BOOLEAN]
       ELSE paned = [a \in Agents |-> a \in FixedPaned]
  /\ inbox = [a \in Agents |-> <<>>]
  /\ stealMsg = None
  /\ queue = <<>>
  /\ holder = None
  /\ meta = None
  /\ pidOK = [a \in Agents |-> FALSE]
  /\ checking = None
  /\ tickFor = None
  /\ cause = "none"
  /\ grantedSince = [a \in Agents |-> FALSE]
  /\ watchers = 0
  /\ exitHeld = FALSE
  /\ exitFree = 0
  /\ mutex = "free"
  /\ deaths = 0
  /\ watcherDeaths = 0
  /\ handSteals = 0

\* RemoveMeta lands with the state write that moves the holder, so meta never
\* names a holder the state has dropped; WriteMeta follows as its own step.
Commit(q, h, p, chk) ==
  LET grant == h = None /\ q # <<>> /\ p[Head(q)]
      nh    == IF grant THEN Head(q) ELSE h
      nq    == IF grant THEN Tail(q) ELSE q
      moved == nh # holder
  IN /\ queue' = nq
     /\ holder' = nh
     /\ meta' = IF moved THEN None ELSE meta
     /\ pidOK' = p
     /\ checking' = IF moved /\ CheckNamesHold THEN None ELSE chk
     /\ tickFor' = IF moved THEN None ELSE tickFor
     /\ cause' = IF moved THEN "none" ELSE cause
     /\ grantedSince' = IF moved /\ nh # None
                          THEN [grantedSince EXCEPT ![nh] = TRUE]
                          ELSE grantedSince

Running == watchers > 0

Join(a) ==
  /\ Running
  /\ Pending(a)
  /\ Head(inbox[a]) = "join"
  /\ LET alive == PostingWaiterAlive(a, Tail(inbox[a]))
         p     == [pidOK EXCEPT ![a] = alive]
     IN IF holder = a
          THEN /\ grantedSince' = [grantedSince EXCEPT ![a] = TRUE]
               /\ UNCHANGED <<queue, holder, meta, pidOK, checking, tickFor, cause>>
          ELSE IF a \in Elems(queue)
            THEN Commit(queue, holder, p, checking)
            ELSE Commit(Append(queue, a), holder, p, checking)
  /\ Consume(a)
  /\ UNCHANGED <<agentVars, stealMsg, procVars, deaths>>

Leave(a) ==
  /\ Running
  /\ Pending(a)
  /\ Head(inbox[a]) = "leave"
  /\ IF holder = a
       THEN Commit(queue, None, pidOK, checking)
       ELSE Commit(Remove(queue, a), holder, pidOK, checking)
  /\ Consume(a)
  /\ UNCHANGED <<agentVars, stealMsg, procVars, deaths>>

Steal ==
  /\ Running
  /\ stealMsg # None
  /\ IF holder = stealMsg /\ checking = None
          THEN /\ checking' = holder
               /\ cause' = "steal"
               /\ UNCHANGED <<queue, holder, meta, pidOK, tickFor, grantedSince>>
          ELSE UNCHANGED stateVars
  /\ stealMsg' = None
  /\ UNCHANGED <<agentVars, inbox, procVars, deaths>>

Tick ==
  /\ Running
  /\ holder # None
  /\ checking = None
  /\ tickFor = None
  /\ tickFor' = holder
  /\ UNCHANGED <<queue, holder, meta, pidOK, checking, cause, grantedSince>>
  /\ UNCHANGED <<agentVars, inbox, stealMsg, procVars, deaths>>

Observed ==
  /\ Running
  /\ tickFor # None
  /\ tickFor' = None
  /\ IF checking = None
       THEN LET st == Obs(holder)
            IN /\ cause' = st
               /\ checking' = IF st \in {"idle", "gone"} THEN holder ELSE None
       ELSE UNCHANGED <<checking, cause>>
  /\ UNCHANGED <<queue, holder, meta, pidOK, grantedSince>>
  /\ UNCHANGED <<agentVars, inbox, stealMsg, procVars, deaths>>

CheckDone ==
  /\ Running
  /\ checking # None
  /\ IF holder = checking
       THEN Commit(queue, None, pidOK, None)
       ELSE /\ checking' = None
            /\ UNCHANGED <<queue, holder, meta, pidOK, tickFor, cause, grantedSince>>
  /\ UNCHANGED <<agentVars, inbox, stealMsg, procVars, deaths>>

WaiterGone ==
  /\ Running
  /\ holder = None
  /\ queue # <<>>
  /\ ~pidOK[Head(queue)]
  /\ LET h  == Head(queue)
         st == Obs(h)
     IN IF st \in {"working", "unknown"}
          THEN Commit(Tail(queue), h, pidOK, checking)
          ELSE Commit(Tail(queue), None, pidOK, checking)
  /\ UNCHANGED <<agentVars, inbox, stealMsg, procVars, deaths>>

WriteMeta ==
  /\ Running
  /\ holder # None
  /\ meta = None
  /\ meta' = holder
  /\ UNCHANGED <<queue, holder, pidOK, checking, tickFor, cause, grantedSince>>
  /\ UNCHANGED <<agentVars, inbox, stealMsg, procVars, deaths>>

\* exitFree < 2 bounds the model: an exiting watcher finishes its one re-read
\* before two later watchers have both started and exited.
Empty ==
  /\ Running
  /\ InboxEmpty
  /\ holder = None
  /\ queue = <<>>
  /\ ~exitHeld
  /\ exitFree < 2
  /\ watchers' = watchers - 1
  /\ exitHeld' = TRUE
  /\ checking' = None
  /\ tickFor' = None
  /\ UNCHANGED <<queue, holder, meta, pidOK, cause, grantedSince>>
  /\ UNCHANGED <<agentVars, inbox, stealMsg, exitFree, mutex, watcherDeaths, deaths>>

ExitDropMutex ==
  /\ exitHeld
  /\ exitHeld' = FALSE
  /\ exitFree' = exitFree + 1
  /\ mutex' = "free"
  /\ UNCHANGED <<agentVars, inbox, stealMsg, stateVars, watchers, watcherDeaths, deaths>>

ExitRecheckTakesBack ==
  /\ exitFree > 0
  /\ ~InboxEmpty
  /\ mutex = "free"
  /\ exitFree' = exitFree - 1
  /\ watchers' = watchers + 1
  /\ mutex' = "live"
  /\ UNCHANGED <<agentVars, inbox, stealMsg, stateVars, exitHeld, watcherDeaths, deaths>>

ExitRecheckDone ==
  /\ exitFree > 0
  /\ InboxEmpty \/ mutex # "free"
  /\ exitFree' = exitFree - 1
  /\ UNCHANGED <<agentVars, inbox, stealMsg, stateVars, watchers, exitHeld, mutex, watcherDeaths, deaths>>

DeadMutex == IF FlockMutex THEN "free" ELSE "dead"

WatcherDies ==
  /\ watchers > 0
  /\ watcherDeaths = 0
  /\ watcherDeaths' = 1
  /\ watchers' = watchers - 1
  /\ mutex' = DeadMutex
  /\ checking' = None
  /\ tickFor' = None
  /\ UNCHANGED <<queue, holder, meta, pidOK, cause, grantedSince>>
  /\ UNCHANGED <<agentVars, inbox, stealMsg, exitHeld, exitFree, deaths>>

ExitingWatcherDies ==
  /\ watcherDeaths = 0
  /\ watcherDeaths' = 1
  /\ UNCHANGED <<agentVars, inbox, stealMsg, stateVars, watchers, deaths>>
  /\ \/ /\ exitHeld
        /\ exitHeld' = FALSE
        /\ mutex' = DeadMutex
        /\ UNCHANGED exitFree
     \/ /\ exitFree > 0
        /\ exitFree' = exitFree - 1
        /\ UNCHANGED <<exitHeld, mutex>>

SetSess(a, s) == sess' = [sess EXCEPT ![a] = s]

EnsureWatcher(a) ==
  \/ /\ mutex = "free"
     /\ mutex' = "live"
     /\ watchers' = watchers + 1
     /\ UNCHANGED sawDead
  \/ /\ mutex = "live"
     /\ UNCHANGED <<mutex, watchers, sawDead>>
  \/ /\ mutex = "dead"
     /\ sawDead' = [sawDead EXCEPT ![a] = TRUE]
     /\ UNCHANGED <<mutex, watchers>>

AgentJoin(a) ==
  /\ pc[a] = "out"
  /\ ~Pending(a)
  /\ Post(a, "join")
  /\ pc' = [pc EXCEPT ![a] = "joined"]
  /\ SetSess(a, "working")
  /\ grantedSince' = [grantedSince EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<sawDead, paned, stealMsg, queue, holder, meta, pidOK, checking, tickFor, cause>>
  /\ UNCHANGED <<procVars, deaths>>

AgentEnsure(a) ==
  /\ pc[a] \in {"joined", "leaving"}
  /\ EnsureWatcher(a)
  /\ pc' = [pc EXCEPT ![a] = IF pc[a] = "joined" THEN "waiting" ELSE "releasing"]
  /\ UNCHANGED <<sess, paned, inbox, stealMsg, stateVars, exitHeld, exitFree, watcherDeaths, deaths>>

AgentRecheck(a) ==
  /\ pc[a] \in {"waiting", "releasing"}
  /\ mutex # "live"
  /\ ~sawDead[a]
  /\ EnsureWatcher(a)
  /\ UNCHANGED <<pc, sess, paned, inbox, stealMsg, stateVars, exitHeld, exitFree, watcherDeaths, deaths>>

\* A dead mkdir mutex is taken over in two moves, read then replace: a
\* directory cannot be swapped atomically.
AgentTakeOver(a) ==
  /\ sawDead[a]
  /\ pc[a] \in {"waiting", "releasing"}
  /\ sawDead' = [sawDead EXCEPT ![a] = FALSE]
  /\ mutex' = "live"
  /\ watchers' = watchers + 1
  /\ UNCHANGED <<pc, sess, paned, inbox, stealMsg, stateVars, exitHeld, exitFree, watcherDeaths, deaths>>

AgentSeesGrant(a) ==
  /\ pc[a] = "waiting"
  /\ holder = a
  /\ meta = a
  /\ pc' = [pc EXCEPT ![a] = "holding"]
  /\ sawDead' = [sawDead EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<sess, paned, inbox, stealMsg, stateVars, procVars, deaths>>

\* Its join was applied and it is in neither place: its grant was broken
\* before it read the state.
AgentSeesBreak(a) ==
  /\ AcquireSeesBreak
  /\ pc[a] = "waiting"
  /\ holder # a
  /\ a \notin Elems(queue)
  /\ ~Pending(a)
  /\ pc' = [pc EXCEPT ![a] = "out"]
  /\ sawDead' = [sawDead EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<sess, paned, inbox, stealMsg, stateVars, procVars, deaths>>

\* The Bash limit cuts the wait off; 600 s is far longer than the watcher
\* takes to apply a message, so the cut comes after the join was applied.
AgentCutOff(a) ==
  /\ pc[a] = "waiting"
  /\ ~Pending(a)
  /\ pc' = [pc EXCEPT ![a] = "cutoff"]
  /\ sawDead' = [sawDead EXCEPT ![a] = FALSE]
  /\ pidOK' = [pidOK EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<sess, paned, inbox, stealMsg, queue, holder, meta, checking, tickFor, cause>>
  /\ UNCHANGED <<grantedSince, procVars, deaths>>

AgentRetry(a) ==
  /\ pc[a] = "cutoff"
  /\ sess[a] = "working"
  /\ Post(a, "join")
  /\ pc' = [pc EXCEPT ![a] = "joined"]
  /\ UNCHANGED <<sess, sawDead, paned, stealMsg, stateVars, procVars, deaths>>

AgentWalksAway(a) ==
  /\ pc[a] \in {"waiting", "cutoff"}
  /\ pc' = [pc EXCEPT ![a] = "out"]
  /\ \E s \in {"working", "idle", "blocked"} : SetSess(a, s)
  /\ sawDead' = [sawDead EXCEPT ![a] = FALSE]
  /\ pidOK' = [pidOK EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<paned, inbox, stealMsg, queue, holder, meta, checking, tickFor, cause>>
  /\ UNCHANGED <<grantedSince, procVars, deaths>>

AgentRelease(a) ==
  /\ pc[a] = "holding"
  /\ sess[a] = "working"
  /\ Post(a, "leave")
  /\ pc' = [pc EXCEPT ![a] = "leaving"]
  /\ UNCHANGED <<sess, sawDead, paned, stealMsg, stateVars, procVars, deaths>>

AgentReleaseDone(a) ==
  /\ pc[a] = "releasing"
  /\ holder # a
  /\ pc' = [pc EXCEPT ![a] = "out"]
  /\ sawDead' = [sawDead EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<sess, paned, inbox, stealMsg, stateVars, procVars, deaths>>

HolderSess(a, from, to) ==
  /\ pc[a] = "holding" /\ sess[a] = from
  /\ SetSess(a, to)
  /\ UNCHANGED <<pc, sawDead, paned, inbox, stealMsg, stateVars, procVars, deaths>>

HolderBlocks(a)   == HolderSess(a, "working", "blocked")
CalebAnswers(a)   == HolderSess(a, "blocked", "working")
HolderGoesIdle(a) == HolderSess(a, "working", "idle")
HolderPrompted(a) == HolderSess(a, "idle", "working")

SessionDrifts(a) ==
  /\ pc[a] = "out"
  /\ Involved(a)
  /\ \E s \in {"working", "idle", "blocked"} \ {sess[a]} : SetSess(a, s)
  /\ UNCHANGED <<pc, sawDead, paned, inbox, stealMsg, stateVars, procVars, deaths>>

GoesAway(a) ==
  /\ deaths < MaxDeaths
  /\ deaths' = 1
  /\ pc' = [pc EXCEPT ![a] = "dead"]
  /\ SetSess(a, "gone")
  /\ sawDead' = [sawDead EXCEPT ![a] = FALSE]
  /\ pidOK' = [pidOK EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<paned, inbox, stealMsg, queue, holder, meta, checking, tickFor, cause>>
  /\ UNCHANGED <<grantedSince, procVars>>

AgentCrashes(a) == pc[a] \notin {"dead", "holding"} /\ Involved(a) /\ GoesAway(a)

SessionCleared(a) == pc[a] = "holding" /\ GoesAway(a)

CalebSteals(e) ==
  /\ holder # None
  /\ stealMsg = None
  /\ stealMsg' = e
  /\ IF mutex = "free"
       THEN /\ mutex' = "live"
            /\ watchers' = watchers + 1
       ELSE UNCHANGED <<mutex, watchers>>
  /\ UNCHANGED <<agentVars, inbox, stateVars, exitHeld, exitFree, watcherDeaths, deaths>>

UnknownStuck == holder # None /\ ~paned[holder] /\ sess[holder] \in {"idle", "gone"}

StealStuck == UnknownStuck /\ CalebSteals(holder) /\ UNCHANGED handSteals

\* Unbounded hand steals of a holder that is not stuck can starve any waiter,
\* so liveness assumes they are finite: one per behavior.
HandSteal(e) ==
  /\ ~(UnknownStuck /\ e = holder)
  /\ CalebSteals(e)
  /\ IF BoundHandSteals
       THEN handSteals = 0 /\ handSteals' = 1
       ELSE UNCHANGED handSteals

WatcherNext ==
  \/ \E a \in Agents : Join(a) \/ Leave(a)
  \/ Steal \/ Tick \/ Observed \/ CheckDone \/ WaiterGone \/ WriteMeta
  \/ Empty \/ ExitDropMutex \/ ExitRecheckTakesBack \/ ExitRecheckDone

QueueMoves(a) ==
  \/ AgentJoin(a) \/ AgentEnsure(a) \/ AgentRecheck(a) \/ AgentTakeOver(a)
  \/ AgentSeesGrant(a) \/ AgentSeesBreak(a) \/ AgentRelease(a) \/ AgentReleaseDone(a)

AgentNext(a) ==
  \/ QueueMoves(a)
  \/ /\ a \notin Limited
     /\ \/ AgentCutOff(a) \/ AgentRetry(a) \/ AgentWalksAway(a)
        \/ HolderBlocks(a) \/ CalebAnswers(a) \/ HolderGoesIdle(a) \/ HolderPrompted(a)
        \/ SessionDrifts(a) \/ AgentCrashes(a) \/ SessionCleared(a)

CalebNext == (StuckSteals /\ StealStuck) \/ (HandSteals /\ \E e \in Agents : HandSteal(e))

Next ==
  \/ /\ \/ WatcherNext
        \/ \E a \in Agents : AgentNext(a)
        \/ WatcherDies \/ ExitingWatcherDies
     /\ UNCHANGED handSteals
  \/ CalebNext

Fairness ==
  /\ \A a \in Agents : WF_fvars(Join(a)) /\ WF_fvars(Leave(a))
  /\ WF_fvars(Steal) /\ WF_fvars(Tick) /\ WF_fvars(Observed) /\ WF_fvars(CheckDone)
  /\ WF_fvars(WaiterGone) /\ WF_fvars(WriteMeta) /\ WF_fvars(Empty)
  /\ WF_fvars(ExitDropMutex) /\ WF_fvars(ExitRecheckTakesBack) /\ WF_fvars(ExitRecheckDone)
  /\ \A a \in Agents :
       /\ WF_fvars(AgentEnsure(a)) /\ WF_fvars(AgentRecheck(a))
       /\ WF_fvars(AgentTakeOver(a)) /\ WF_fvars(AgentRetry(a))
       /\ WF_fvars(AgentReleaseDone(a))
       /\ SF_fvars(AgentSeesGrant(a)) /\ WF_fvars(AgentSeesBreak(a))
  /\ SF_fvars(StuckSteals /\ StealStuck)

Spec == Init /\ [][Next]_vars /\ Fairness

View ==
  << pc, [a \in Agents |-> IF Involved(a) THEN sess[a] ELSE "working"], sawDead, paned,
     inbox, stealMsg, queue, holder, meta, [a \in Agents |-> a \in Elems(queue) /\ pidOK[a]],
     checking, tickFor, IF holder = None THEN "none" ELSE cause,
     [a \in Agents |-> pc[a] \in Waiting /\ grantedSince[a]],
     procVars, deaths, handSteals >>

Symmetry == Permutations(Agents)

MutualExclusion ==
  /\ watchers <= 1
  /\ (mutex = "live") = (watchers + (IF exitHeld THEN 1 ELSE 0) = 1)

QueueWellFormed ==
  /\ holder \notin Elems(queue)
  /\ Len(queue) = Cardinality(Elems(queue))

MetaMatchesState == meta # None => meta = holder

DroppedOnlyAfterGrant ==
  \A a \in Agents :
    (pc[a] = "waiting" /\ holder # a /\ a \notin Elems(queue) /\ ~Pending(a))
      => grantedSince[a]

Broke ==
  /\ holder # None
  /\ holder' # holder
  /\ ~Applies(holder, "leave")

NeverBreakWorking == [][Broke => cause \in {"idle", "gone", "steal"}]_vars

BreakChecksFirst == [][Broke => checking = holder /\ checking' = None]_vars

Removed == Elems(queue) \ (Elems(queue') \cup {holder'})

GaveUp(a) ==
  \/ Applies(a, "leave")
  \/ ~pidOK[a] /\ Obs(a) \in {"idle", "blocked", "gone"}

Fifo ==
  [][ /\ \A x, y \in Elems(queue) \cap Elems(queue') :
           Pos(queue, x) < Pos(queue, y) => Pos(queue', x) < Pos(queue', y)
      /\ \A x \in Elems(queue') \ Elems(queue), y \in Elems(queue') \cap Elems(queue) :
           Pos(queue', y) < Pos(queue', x)
      /\ \A a \in Removed : GaveUp(a)
      /\ (holder' # holder /\ holder' # None) =>
           IF holder' \in Elems(queue)
             THEN \A y \in Elems(queue) :
                    Pos(queue, y) < Pos(queue, holder') => y \in Removed
             ELSE queue = <<>>
    ]_vars

NoLostJoin ==
  \A a \in Agents :
    (pc[a] \in {"joined", "waiting"} /\ Pending(a))
      ~> (~Pending(a) \/ pc[a] \notin {"joined", "waiting"})

NoLostLeave ==
  \A a \in Agents :
    (pc[a] \in {"leaving", "releasing"} /\ Pending(a))
      ~> (~Pending(a) \/ pc[a] \notin {"leaving", "releasing"})

\* The spec's holder fairness as an assumption over what the agent does: one
\* that keeps a hold it is still using, or was granted after walking away,
\* ends idle or gone for good, since Caleb answers every block and work ends.
HoldersLetGo ==
  \A a \in Agents :
    <>[](holder = a /\ pc[a] \in {"holding", "out"}) => <>[](sess[a] \in {"idle", "gone"})

EveryWaiterServed ==
  HoldersLetGo => \A a \in Agents : (pc[a] \in Waiting) ~> (pc[a] \notin Waiting)

=============================================================================
