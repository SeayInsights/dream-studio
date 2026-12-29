--  Event_Text: the three text grammars the event validation gate relies on.
--
--  Pure SPARK, no heap, no I/O. Each function is total on every string within the
--  stated bound: GNATprove proves that none of them can raise (index, range, overflow).
--
--  They are line-for-line ports of validator.rs, which are ports of what Python does:
--    Event_Type_Shape_Ok   ^[a-z]+\.[a-z_]+\.[a-z_]+$   ($ also matches before ONE final LF)
--    Uuid_Ok               uuid.UUID(s) succeeds
--    Timestamp_Ok          datetime.fromisoformat(s.replace("Z", "+00:00")) succeeds
--
--  Known, deliberate differences from Python (the same ones the Rust port has, see
--  rust/ds-events/src/validator.rs): ISO week dates and a non-ASCII separator are
--  rejected, and int(x, 16) is read as ASCII only. The core is the stricter side there.

package Event_Text with SPARK_Mode, Pure is

   Max_Text : constant := 128;
   --  Longest string the core looks at. The caller flags anything longer as an overflow
   --  and the gate then refuses the event (fails closed).

   Max_Work : constant := 6 * Max_Text;
   --  Room for a timestamp in which every 'Z' became "+00:00".

   LF : constant Character := Character'Val (10);

   function Kept_Last (S : String) return Natural is
     (if S'Length > 0 and then S (S'Last) = LF then S'Last - 1 else S'Last)
   with Pre  => S'First = 1 and then S'Last in 0 .. Max_Text,
        Post => Kept_Last'Result <= S'Last;
   --  The last index the event-type pattern looks at: a single final LF is ignored.

   function Event_Type_Shape_Ok (S : String) return Boolean
   with Pre  => S'First = 1 and then S'Last in 0 .. Max_Text,
        Post => (if Event_Type_Shape_Ok'Result
                 then Kept_Last (S) >= 5
                      and then (for all I in 1 .. Kept_Last (S) =>
                                  S (I) in 'a' .. 'z' | '_' | '.'));
   --  True only if the text (minus one final LF) is three non-empty parts separated by two
   --  dots; the first part is a-z only, the others a-z and underscore.

   function Uuid_Ok (S : String) return Boolean
   with Pre  => S'First = 1 and then S'Last in 0 .. Max_Text,
        Post => (if Uuid_Ok'Result then S'Length >= 32);

   function Timestamp_Ok (S : String) return Boolean
   with Pre => S'First = 1 and then S'Last in 0 .. Max_Text;

   --  Exposed for the vector driver and for the proof, which checks the pieces
   --  separately from the composed functions above.
   function Iso_Ok (T : String) return Boolean
   with Pre  => T'First = 1 and then T'Last in 0 .. Max_Work,
        Post => (if Iso_Ok'Result then T'Length >= 8);

   function Int16_Ok (S : String) return Boolean
   with Pre  => S'First = 1 and then S'Last in 0 .. Max_Work;
   --  int(S, 16) succeeds, ASCII only: blanks around, one sign, an optional 0x, digits with
   --  single underscores between them.

end Event_Text;
