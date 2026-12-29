--  Event_Gate: the DECISION CORE of the event validation gate.
--
--  Given an already-parsed event (flattened into plain bounded records by the I/O edge) and the
--  list of allowed event types, Validate answers one of
--      Accepted | Refused (with every rule that failed, in order) | Unvalidatable_Input |
--      Too_Large
--  It ports the rules of core/validation/event_validator.py as the Rust crate rust/ds-events
--  (validator.rs) has them. Parsing JSON, reading the taxonomy file, formatting the refusal
--  texts and the database stay outside: the core sees records and bounded strings only.
--
--  PROPERTIES (stated again in kernel/spark/PROPERTIES.md; GNATprove proves the ones in the
--  postcondition of Validate and the absence of run-time errors everywhere):
--
--   P1  Total.  Validate is defined for every Event and Taxonomy value; it cannot raise
--       (no index, range, overflow, division or length error), and it has no precondition.
--   P2  Fail closed on size.  If the edge could not fit the event in the bounds (Overflow), the
--       answer is Too_Large and never Accepted. Default-initialised verdicts are Too_Large.
--   P3  Accepted means every rule passes.  An event is Accepted only if every required key
--       (event_id, event_type, timestamp, trace, severity, payload) is present, no key outside
--       the nine the schema names is present, its event type is one of the allowed types, its
--       severity is one of the five, and every other rule below holds. Equivalently: the set of
--       reasons returned is exactly the set of rules that fail, and Accepted is the empty set.
--   P4  Order.  The reasons are listed in the order Python and Rust check them, each at most
--       once, so the first reason is the first failing rule.
--   P5  A value Python would raise on (a truthy event_type, event_id or timestamp that is not a
--       string) is never Accepted and is reported as Unvalidatable_Input, not as an ordinary
--       refusal.
--
--  What the contracts do NOT say: that the rules themselves are the right ones. They say the
--  code does what the rules say; the golden vectors say the rules match Python.

with Event_Text;

package Event_Gate with SPARK_Mode, Preelaborate is

   Max_Text    : constant := Event_Text.Max_Text;
   Max_Entries : constant := 16;    --  keys per object the core looks at
   Max_Types   : constant := 256;   --  allowed event types

   subtype Text_Length is Natural range 0 .. Max_Text;

   --  A string of at most Max_Text bytes (UTF-8 bytes of the JSON string).
   type Text is record
      Len  : Text_Length := 0;
      Data : String (1 .. Max_Text) := (others => ' ');
   end record;

   --  No function in this core returns an unconstrained String: such a result lives on the Ada
   --  secondary stack, which in the non-tasking runtime is one object for the whole process
   --  (so two threads calling the core would corrupt each other). A text is compared and passed
   --  on as the slice T.Data (1 .. T.Len), which is passed by reference; a function that must
   --  hand back a text returns the Text record itself. restrictions.adc makes the compiler
   --  reject any use of the secondary stack.
   function Same (T : Text; S : String) return Boolean is (T.Data (1 .. T.Len) = S);

   function Same_Text (A, B : Text) return Boolean is
     (A.Data (1 .. A.Len) = B.Data (1 .. B.Len));

   ---------------------------------------------------------------------------
   --  The event, as the edge hands it over
   ---------------------------------------------------------------------------

   type Value_Kind is
     (Null_Value, Bool_Value, Number_Value, String_Value, Array_Value, Object_Value);

   subtype JSON_Number is Long_Float range -1.0E308 .. 1.0E308;
   --  The edge clamps a number to this range; clamping keeps "is it zero" and "is it in 0..1".

   --  One key of an object, with the facts about its value the rules need.
   type Entry_Type is record
      Key  : Text;
      Kind : Value_Kind := Null_Value;
      Flag : Boolean := False;    --  Bool_Value: the value. Array/Object: it is not empty.
      Num  : JSON_Number := 0.0;  --  Number_Value
      Str  : Text;                --  String_Value
   end record;

   subtype Entry_Count is Natural range 0 .. Max_Entries;
   type Entry_Array is array (1 .. Max_Entries) of Entry_Type;

   type Object_View is record
      Count : Entry_Count := 0;
      Items : Entry_Array;
   end record;

   --  Top is the event object. Trace and Actor are the contents of the "trace" and "actor"
   --  values and mean something only when that value is an object. Overflow is set by the edge
   --  when a string is longer than Max_Text or an object has more than Max_Entries keys.
   type Event is record
      Top      : Object_View;
      Trace    : Object_View;
      Actor    : Object_View;
      Overflow : Boolean := False;
   end record;

   type Name_Array is array (1 .. Max_Types) of Text;

   type Taxonomy is record
      Count : Natural range 0 .. Max_Types := 0;
      Names : Name_Array;
   end record;

   ---------------------------------------------------------------------------
   --  Reading an object
   ---------------------------------------------------------------------------

   --  Key names, each written once: a string literal repeated at every use is a fresh term to
   --  the provers, a named constant is the same term everywhere.
   K_Event_Id : constant String := "event_id";
   K_Event_Type : constant String := "event_type";
   K_Timestamp : constant String := "timestamp";
   K_Trace : constant String := "trace";
   K_Severity : constant String := "severity";
   K_Payload : constant String := "payload";
   K_Actor : constant String := "actor";
   K_Confidence_Score : constant String := "confidence_score";
   K_Source_Type : constant String := "source_type";
   K_Actor_Id : constant String := "actor_id";
   K_Org_Id : constant String := "org_id";
   K_Actor_Type : constant String := "actor_type";

   --  Index of the first entry named Key, or 0.
   function Find (V : Object_View; Key : String) return Natural
   with Post => Find'Result <= V.Count
                and then (if Find'Result > 0
                          then Same (V.Items (Find'Result).Key, Key)
                          else (for all I in 1 .. V.Count => not Same (V.Items (I).Key, Key)))
                and then (for all I in 1 .. Find'Result - 1 =>
                            not Same (V.Items (I).Key, Key));

   function Has (V : Object_View; Key : String) return Boolean is (Find (V, Key) > 0);

   function Kind_Is (V : Object_View; Key : String; K : Value_Kind) return Boolean is
     (Find (V, Key) > 0 and then V.Items (Find (V, Key)).Kind = K);

   --  Python truthiness of a value.
   function Is_Truthy (E : Entry_Type) return Boolean is
     (case E.Kind is
         when Null_Value                           => False,
         when Bool_Value | Array_Value | Object_Value => E.Flag,
         when Number_Value                         => E.Num /= 0.0,
         when String_Value                         => E.Str.Len > 0);

   function Truthy (V : Object_View; Key : String) return Boolean is
     (Find (V, Key) > 0 and then Is_Truthy (V.Items (Find (V, Key))));

   function Text_Of (V : Object_View; Key : String) return Text is
     (V.Items (Find (V, Key)).Str)
   with Pre => Kind_Is (V, Key, String_Value);

   ---------------------------------------------------------------------------
   --  The rules, in plain terms (these are what a reviewer reads)
   ---------------------------------------------------------------------------

   function Is_Severity (T : Text) return Boolean is
     (Same (T, "info") or else Same (T, "low") or else Same (T, "medium")
      or else Same (T, "high") or else Same (T, "critical"));

   function Is_Actor_Type (T : Text) return Boolean is
     (Same (T, "user") or else Same (T, "org") or else Same (T, "service_account"));

   function Is_Source_Type (T : Text) return Boolean is
     (Same (T, "confirmed") or else Same (T, "inferred") or else Same (T, "weak_inference"));

   function Is_Top_Key (T : Text) return Boolean is
     (Same (T, "event_id") or else Same (T, "event_type") or else Same (T, "timestamp")
      or else Same (T, "trace") or else Same (T, "severity") or else Same (T, "payload")
      or else Same (T, "actor") or else Same (T, "confidence_score")
      or else Same (T, "source_type"));

   function Is_Trace_Key (T : Text) return Boolean is
     (Same (T, "project_id") or else Same (T, "prd_id") or else Same (T, "task_id")
      or else Same (T, "agent_id") or else Same (T, "workflow_id")
      or else Same (T, "execution_id"));

   --  The three text grammars of Event_Text, applied to a Text (the slice is within bounds by
   --  the type of Text).
   function Type_Shape_Ok (T : Text) return Boolean is
     (Event_Text.Event_Type_Shape_Ok (T.Data (1 .. T.Len)));

   function Uuid_Ok (T : Text) return Boolean is (Event_Text.Uuid_Ok (T.Data (1 .. T.Len)));

   function Timestamp_Ok (T : Text) return Boolean is
     (Event_Text.Timestamp_Ok (T.Data (1 .. T.Len)));

   --  Required by the schema: all six keys are present (whatever their value).
   function Has_Required_Keys (V : Object_View) return Boolean is
     (Has (V, K_Event_Id) and then Has (V, K_Event_Type) and then Has (V, K_Timestamp)
      and then Has (V, K_Trace) and then Has (V, K_Severity) and then Has (V, K_Payload));

   --  additionalProperties: false at the top level.
   function Top_Keys_Known (V : Object_View) return Boolean is
     (for all I in 1 .. V.Count => Is_Top_Key (V.Items (I).Key));

   --  trace: only the six id keys, each a string.
   function Trace_Props_Ok (T : Object_View) return Boolean is
     (for all I in 1 .. T.Count =>
        Is_Trace_Key (T.Items (I).Key) and then T.Items (I).Kind = String_Value);

   --  actor (optional): an object; actor_id and org_id strings; actor_type one of three.
   function Actor_Props_Ok (A : Object_View) return Boolean is
     (for all I in 1 .. A.Count =>
        (if Same (A.Items (I).Key, K_Actor_Id) or else Same (A.Items (I).Key, K_Org_Id)
         then A.Items (I).Kind = String_Value)
        and then
        (if Same (A.Items (I).Key, K_Actor_Type)
         then A.Items (I).Kind = String_Value and then Is_Actor_Type (A.Items (I).Str)));

   function Actor_Ok (E : Event) return Boolean is
     (not Has (E.Top, K_Actor)
      or else (Kind_Is (E.Top, K_Actor, Object_Value) and then Actor_Props_Ok (E.Actor)));

   --  confidence_score (optional): a number from 0 to 1.
   function Confidence_Ok (V : Object_View) return Boolean is
     (not Has (V, K_Confidence_Score)
      or else (Kind_Is (V, K_Confidence_Score, Number_Value)
               and then V.Items (Find (V, K_Confidence_Score)).Num in 0.0 .. 1.0));

   --  source_type (optional): one of three strings.
   function Source_Ok (V : Object_View) return Boolean is
     (not Has (V, K_Source_Type)
      or else (Kind_Is (V, K_Source_Type, String_Value)
               and then Is_Source_Type (Text_Of (V, K_Source_Type))));

   --  The JSON Schema (canonical_event_v1_schema.json, draft 7, "format" not asserted).
   function Schema_Ok (E : Event) return Boolean is
     (Top_Keys_Known (E.Top)
      and then Has_Required_Keys (E.Top)
      and then Kind_Is (E.Top, K_Event_Id, String_Value)
      and then Kind_Is (E.Top, K_Event_Type, String_Value)
      and then Type_Shape_Ok (Text_Of (E.Top, K_Event_Type))
      and then Kind_Is (E.Top, K_Timestamp, String_Value)
      and then Kind_Is (E.Top, K_Trace, Object_Value)
      and then Trace_Props_Ok (E.Trace)
      and then Kind_Is (E.Top, K_Severity, String_Value)
      and then Is_Severity (Text_Of (E.Top, K_Severity))
      and then Kind_Is (E.Top, K_Payload, Object_Value)
      and then Actor_Ok (E)
      and then Confidence_Ok (E.Top)
      and then Source_Ok (E.Top))
   with Post => (if Schema_Ok'Result
                 then Has_Required_Keys (E.Top)
                      and then Top_Keys_Known (E.Top)
                      and then Kind_Is (E.Top, K_Event_Type, String_Value)
                      and then Kind_Is (E.Top, K_Severity, String_Value)
                      and then Is_Severity (Text_Of (E.Top, K_Severity)));

   function Taxonomy_Has (Tx : Taxonomy; T : Text) return Boolean is
     (for some I in 1 .. Tx.Count => Same_Text (Tx.Names (I), T));

   function Trace_Any_Truthy (T : Object_View) return Boolean is
     (for some I in 1 .. T.Count => Is_Truthy (T.Items (I)));

   ---------------------------------------------------------------------------
   --  Verdicts
   ---------------------------------------------------------------------------

   --  In the order the rules are checked. Trace_Not_Object and Trace_Empty are the two answers
   --  of one step and never occur together.
   type Rule is
     (Event_Type_Missing,   --  step 1: no event_type, or a falsy one
      Event_Type_Unknown,   --  step 1: a string that is not an allowed type
      Schema_Invalid,       --  step 2: the JSON Schema fails
      Event_Type_Format,    --  step 3: not domain.entity.action
      Trace_Not_Object,     --  step 4
      Trace_Empty,          --  step 4: no trace id with a truthy value
      Event_Id_Invalid,     --  step 5
      Timestamp_Invalid,    --  step 6
      Severity_Invalid);    --  step 7

   --  Does rule R fail for this event? (Not meaningful for Unvalidatable events.)
   function Fails (E : Event; Tx : Taxonomy; R : Rule) return Boolean is
     (case R is
         when Event_Type_Missing =>
            not Truthy (E.Top, K_Event_Type),
         when Event_Type_Unknown =>
            Truthy (E.Top, K_Event_Type)
            and then Kind_Is (E.Top, K_Event_Type, String_Value)
            and then not Taxonomy_Has (Tx, Text_Of (E.Top, K_Event_Type)),
         when Schema_Invalid =>
            not Schema_Ok (E),
         when Event_Type_Format =>
            Truthy (E.Top, K_Event_Type)
            and then Kind_Is (E.Top, K_Event_Type, String_Value)
            and then not Type_Shape_Ok (Text_Of (E.Top, K_Event_Type)),
         when Trace_Not_Object =>
            Has (E.Top, K_Trace) and then not Kind_Is (E.Top, K_Trace, Object_Value),
         when Trace_Empty =>
            not Has (E.Top, K_Trace)
            or else (Kind_Is (E.Top, K_Trace, Object_Value)
                     and then not Trace_Any_Truthy (E.Trace)),
         when Event_Id_Invalid =>
            Truthy (E.Top, K_Event_Id)
            and then Kind_Is (E.Top, K_Event_Id, String_Value)
            and then not Uuid_Ok (Text_Of (E.Top, K_Event_Id)),
         when Timestamp_Invalid =>
            Truthy (E.Top, K_Timestamp)
            and then Kind_Is (E.Top, K_Timestamp, String_Value)
            and then not Timestamp_Ok (Text_Of (E.Top, K_Timestamp)),
         when Severity_Invalid =>
            Truthy (E.Top, K_Severity)
            and then not (Kind_Is (E.Top, K_Severity, String_Value)
                          and then Is_Severity (Text_Of (E.Top, K_Severity))));

   --  Python raises on these (str.replace or uuid.UUID on a non-string; an unhashable or
   --  non-string event_type reaching re.match). The event cannot be judged and is not accepted.
   function Unvalidatable (E : Event) return Boolean is
     ((Truthy (E.Top, K_Event_Type) and then not Kind_Is (E.Top, K_Event_Type, String_Value))
      or else (Truthy (E.Top, K_Event_Id) and then not Kind_Is (E.Top, K_Event_Id, String_Value))
      or else (Truthy (E.Top, K_Timestamp)
               and then not Kind_Is (E.Top, K_Timestamp, String_Value)));

   Max_Rules : constant := 9;   --  Rule'Pos (Rule'Last) + 1

   type Rule_Array is array (1 .. Max_Rules) of Rule;

   type Rule_List is record
      Count : Natural range 0 .. Max_Rules := 0;
      Items : Rule_Array := (others => Rule'First);
   end record;

   function Has_Reason (L : Rule_List; R : Rule) return Boolean is
     (for some I in 1 .. L.Count => L.Items (I) = R);

   function Increasing (L : Rule_List) return Boolean is
     (for all I in 2 .. L.Count => L.Items (I - 1) < L.Items (I));

   type Status is (Accepted, Refused, Unvalidatable_Input, Too_Large);

   --  The default verdict refuses: a verdict nobody filled in never reads as Accepted.
   type Verdict is record
      State   : Status := Too_Large;
      Reasons : Rule_List;
   end record;

   function Validate (E : Event; Tx : Taxonomy) return Verdict
   with Post =>
     --  P2
     ((Validate'Result.State = Too_Large) = E.Overflow)
     --  P5
     and then (if not E.Overflow and then Unvalidatable (E)
               then Validate'Result.State = Unvalidatable_Input)
     --  P3, P4
     and then (if not E.Overflow and then not Unvalidatable (E)
               then Validate'Result.State in Accepted | Refused
                    and then (Validate'Result.State = Accepted)
                             = (Validate'Result.Reasons.Count = 0)
                    and then Increasing (Validate'Result.Reasons)
                    and then (for all R in Rule =>
                                Has_Reason (Validate'Result.Reasons, R) = Fails (E, Tx, R)))
     --  reasons are listed only for a refusal
     and then (if Validate'Result.State /= Refused then Validate'Result.Reasons.Count = 0)
     --  P3, spelled out
     and then (if Validate'Result.State = Accepted
               then not E.Overflow
                    and then Has_Required_Keys (E.Top)
                    and then Top_Keys_Known (E.Top)
                    and then Schema_Ok (E)
                    and then Kind_Is (E.Top, K_Event_Type, String_Value)
                    and then Taxonomy_Has (Tx, Text_Of (E.Top, K_Event_Type))
                    and then Kind_Is (E.Top, K_Severity, String_Value)
                    and then Is_Severity (Text_Of (E.Top, K_Severity)));

   --  Exposed so the proof (and a reader) can state the list invariant once.
   procedure Push (L : in out Rule_List; R : Rule)
   with Pre  => L.Count < Max_Rules and then (for all I in 1 .. L.Count => L.Items (I) < R),
        Post => L.Count = L'Old.Count + 1
                and then L.Items (L.Count) = R
                and then (for all I in 1 .. L'Old.Count => L.Items (I) = L'Old.Items (I))
                and then (if Increasing (L'Old) then Increasing (L))
                and then (for all Q in Rule =>
                            Has_Reason (L, Q) = (Has_Reason (L'Old, Q) or else Q = R));

end Event_Gate;
