--  Dsk_Abi: the C ABI of the SPARK decision core (header: ds_spark_core.h, same directory).
--
--  The ABI types are flat records of fixed-size integers and byte buffers. Nothing here is an
--  Ada enumeration, Boolean, access value or unconstrained array, so C and Rust can build and
--  read them without knowing Ada's representation choices. Each exported procedure
--    * validates every field it is about to rely on (a count out of range, a flag other than 0 or
--      1, a kind other than 0..5, a string length over 128, a non-finite number) and answers
--      Rc = Bad_Input with a fail-closed result instead of running the core on a value the core
--      was not proved for;
--    * copies the C records into the core's own records (event: about 14 KB, taxonomy: about
--      34 KB, route table: about 70 KB of stack);
--    * calls the proved core and copies the verdict back.
--  The body is analysed by GNATprove like the rest of src/, so no exception can leave it.
--
--  Calling convention: every parameter is a pointer to the record (Ada passes records of
--  Convention C by reference in every mode). Pointers must be non-null, aligned and valid for
--  the size of the record; that is the caller's obligation and is not checkable here.

with Interfaces;
with Event_Gate;
with Event_Routes;

package Dsk_Abi with SPARK_Mode, Preelaborate is

   ABI_Version : constant := 1;

   subtype I32 is Interfaces.Integer_32;
   subtype U8  is Interfaces.Unsigned_8;
   use type I32;
   use type U8;

   --  Return codes (field Rc of every result record).
   Rc_Ok        : constant I32 := 0;
   Rc_Bad_Input : constant I32 := 1;

   --  Status values (Verdict.State); the order of Event_Gate.Status.
   St_Accepted     : constant I32 := 0;
   St_Refused      : constant I32 := 1;
   St_Unvalidatable : constant I32 := 2;
   St_Too_Large    : constant I32 := 3;

   Max_Text    : constant := Event_Gate.Max_Text;     --  128
   Max_Entries : constant := Event_Gate.Max_Entries;  --  16
   Max_Types   : constant := Event_Gate.Max_Types;    --  256
   Max_Routes  : constant := Event_Routes.Max_Routes; --  512
   Max_Rules   : constant := Event_Gate.Max_Rules;    --  9

   type Byte_Array is array (0 .. Max_Text - 1) of U8 with Convention => C;

   --  dsk_text: Len bytes of Data are the string (UTF-8 bytes); the rest is ignored.
   type C_Text is record
      Len  : I32;
      Data : Byte_Array;
   end record with Convention => C;

   --  dsk_entry. Kind: 0 null, 1 bool, 2 number, 3 string, 4 array, 5 object.
   --  Flag (0 or 1): bool value, or "array/object is not empty". Num: finite double.
   type C_Entry is record
      Key  : C_Text;
      Kind : U8;
      Flag : U8;
      Num  : Interfaces.IEEE_Float_64;
      Str  : C_Text;
   end record with Convention => C;

   type C_Entry_Array is array (1 .. Max_Entries) of C_Entry with Convention => C;

   type C_Object is record
      Count : I32;
      Items : C_Entry_Array;
   end record with Convention => C;

   --  dsk_event. Overflow (0 or 1): the edge could not fit the event in the bounds.
   type C_Event is record
      Top      : C_Object;
      Trace    : C_Object;
      Actor    : C_Object;
      Overflow : U8;
   end record with Convention => C;

   type C_Name_Array is array (1 .. Max_Types) of C_Text with Convention => C;

   type C_Taxonomy is record
      Count : I32;
      Names : C_Name_Array;
   end record with Convention => C;

   type C_Reason_Array is array (1 .. Max_Rules) of I32 with Convention => C;

   --  dsk_verdict. Reasons (1 .. Count) are rule numbers 0 .. 8 in the order of
   --  Event_Gate.Rule, strictly increasing. If Rc /= Rc_Ok the other fields are the
   --  fail-closed default: State = St_Too_Large, Count = 0.
   type C_Verdict is record
      Rc      : I32;
      State   : I32;
      Count   : I32;
      Reasons : C_Reason_Array;
   end record with Convention => C;

   type C_Route is record
      Name     : C_Text;
      Business : U8;
      Ai       : U8;
   end record with Convention => C;

   type C_Route_Array is array (1 .. Max_Routes) of C_Route with Convention => C;

   type C_Route_Table is record
      Count : I32;
      Items : C_Route_Array;
   end record with Convention => C;

   --  dsk_destinations. If Rc /= Rc_Ok: Registered = 0, Business = Ai = 1 (over-record).
   type C_Destinations is record
      Rc         : I32;
      Registered : U8;
      Business   : U8;
      Ai         : U8;
   end record with Convention => C;

   --  void dsk_validate (const dsk_event *, const dsk_taxonomy *, dsk_verdict *)
   procedure Validate (E : C_Event; Tx : C_Taxonomy; V : out C_Verdict)
   with Export, Convention => C, External_Name => "dsk_validate",
        Post => (if V.Rc /= Rc_Ok
                 then V.State = St_Too_Large and then V.Count = 0
                 else V.State in St_Accepted .. St_Too_Large
                      and then V.Count in 0 .. Max_Rules
                      and then (V.State = St_Refused) = (V.Count > 0));

   --  void dsk_route_lookup (const dsk_route_table *, const dsk_text *name, dsk_destinations *)
   --  A name longer than 128 bytes cannot be in the table: the caller treats it as unregistered
   --  (both destinations) without calling.
   procedure Route_Lookup (T : C_Route_Table; Name : C_Text; D : out C_Destinations)
   with Export, Convention => C, External_Name => "dsk_route_lookup",
        Post => (if D.Rc /= Rc_Ok
                 then D.Registered = 0 and then D.Business = 1 and then D.Ai = 1);


   --  dsk_check: answer of the two grammar entry points below. Bit is 1 or 0.
   type C_Check is record
      Rc  : I32;
      Bit : U8;
   end record with Convention => C;

   --  void dsk_uuid_ok (const dsk_text *, dsk_check *)       uuid.UUID(s) would succeed
   --  void dsk_timestamp_ok (const dsk_text *, dsk_check *)  fromisoformat(s.replace("Z", ...))
   --  Diagnostic entry points: the replay tests drive the grammars directly with them. A gate
   --  decision goes through Validate.
   procedure Uuid_Ok (S : C_Text; R : out C_Check)
   with Export, Convention => C, External_Name => "dsk_uuid_ok";

   procedure Timestamp_Ok (S : C_Text; R : out C_Check)
   with Export, Convention => C, External_Name => "dsk_timestamp_ok";

   --  void dsk_abi_layout (int32_t out[10]): the sizes the Ada side was built with, so a
   --  caller can refuse to run against a header it was not built from.
   type Layout_Array is array (0 .. 9) of I32 with Convention => C;
   procedure Abi_Layout (Out_Array : out Layout_Array)
   with Export, Convention => C, External_Name => "dsk_abi_layout";

end Dsk_Abi;
