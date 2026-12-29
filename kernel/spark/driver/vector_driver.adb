--  Replays kernel/spark/vectors.tsv against the SPARK core and reports passed/total per kind.
--
--  This is the test driver, not the core: it reads a file and prints, so it is ordinary Ada
--  and is not part of what GNATprove analyses. It holds no decision logic. It only turns the
--  flat vector lines into the core's records and compares the answer with the expected one.
--
--  usage: vector_driver [path/to/vectors.tsv]      exit status 0 only if every vector passed

with Ada.Calendar;
with Ada.Command_Line;
with Ada.Strings.Unbounded; use Ada.Strings.Unbounded;
with Ada.Text_IO;           use Ada.Text_IO;

with Event_Gate;   use Event_Gate;
with Event_Routes;
with Event_Text;

procedure Vector_Driver is

   type Kind_Id is (K_Event, K_Uuid, K_Iso, K_Route);
   Passed : array (Kind_Id) of Natural := (others => 0);
   Total  : array (Kind_Id) of Natural := (others => 0);
   Shown  : Natural := 0;

   procedure Report (K : Kind_Id; Ok : Boolean; What : String) is
   begin
      Total (K) := Total (K) + 1;
      if Ok then
         Passed (K) := Passed (K) + 1;
      elsif Shown < 60 then
         Shown := Shown + 1;
         Put_Line ("FAIL " & Kind_Id'Image (K) & ": " & What);
      end if;
   end Report;

   --  ---- line and field handling -------------------------------------------------

   HT : constant Character := Character'Val (9);

   function Field (Line : String; N : Positive) return String is
      Start : Natural := Line'First;
      Count : Positive := 1;
   begin
      for I in Line'Range loop
         if Line (I) = HT then
            if Count = N then
               return Line (Start .. I - 1);
            end if;
            Count := Count + 1;
            Start := I + 1;
         end if;
      end loop;
      if Count = N then
         return Line (Start .. Line'Last);
      end if;
      return "";
   end Field;

   function Field_Count (Line : String) return Positive is
      N : Positive := 1;
   begin
      for C of Line loop
         if C = HT then
            N := N + 1;
         end if;
      end loop;
      return N;
   end Field_Count;

   function Hex (C : Character) return Natural is
   begin
      case C is
         when '0' .. '9' => return Character'Pos (C) - Character'Pos ('0');
         when 'a' .. 'f' => return Character'Pos (C) - Character'Pos ('a') + 10;
         when 'A' .. 'F' => return Character'Pos (C) - Character'Pos ('A') + 10;
         when others     => raise Program_Error with "bad hex digit in vector file";
      end case;
   end Hex;

   --  The file's text escapes: \\ \t \n \r \xHH
   function Unescape (S : String) return String is
      Buf : String (1 .. S'Length);
      Len : Natural := 0;
      I   : Natural := S'First;
   begin
      while I <= S'Last loop
         Len := Len + 1;
         if S (I) = '\' then
            case S (I + 1) is
               when '\' => Buf (Len) := '\'; I := I + 2;
               when 't' => Buf (Len) := HT; I := I + 2;
               when 'n' => Buf (Len) := Character'Val (10); I := I + 2;
               when 'r' => Buf (Len) := Character'Val (13); I := I + 2;
               when 'x' =>
                  Buf (Len) := Character'Val (Hex (S (I + 2)) * 16 + Hex (S (I + 3)));
                  I := I + 4;
               when others => raise Program_Error with "bad escape in vector file";
            end case;
         else
            Buf (Len) := S (I);
            I := I + 1;
         end if;
      end loop;
      return Buf (1 .. Len);
   end Unescape;

   procedure Set_Text (T : out Text; S : String; Overflow : in out Boolean) is
   begin
      T := (Len => 0, Data => (others => ' '));
      if S'Length > Max_Text then
         Overflow := True;
      else
         T.Len := S'Length;
         T.Data (1 .. S'Length) := S;
      end if;
   end Set_Text;

   --  ---- state built up while reading -------------------------------------------

   Tx     : Taxonomy;
   Routes : Event_Routes.Route_Table;
   Blank  : constant Event := (others => <>);
   Cur    : Event;

   procedure Add_Entry
     (V : in out Object_View; Key, Kind, Val : String; Overflow : in out Boolean) is
   begin
      if V.Count = Max_Entries then
         Overflow := True;
         return;
      end if;
      V.Count := V.Count + 1;
      declare
         E : Entry_Type renames V.Items (V.Count);
      begin
         Set_Text (E.Key, Key, Overflow);
         if Kind = "null" then
            E.Kind := Null_Value;
         elsif Kind = "bool" then
            E.Kind := Bool_Value;
            E.Flag := Val = "true";
         elsif Kind = "number" then
            E.Kind := Number_Value;
            declare
               X : constant Long_Float := Long_Float'Value (Val);
            begin
               E.Num := Long_Float'Max (-1.0E308, Long_Float'Min (1.0E308, X));
            end;
         elsif Kind = "str" then
            E.Kind := String_Value;
            Set_Text (E.Str, Unescape (Val), Overflow);
         elsif Kind = "array" then
            E.Kind := Array_Value;
            E.Flag := Val = "nonempty";
         elsif Kind = "object" then
            E.Kind := Object_Value;
            E.Flag := Val = "nonempty";
         else
            raise Program_Error with "unknown value kind " & Kind;
         end if;
      end;
   end Add_Entry;

   function Describe (V : Verdict) return String is
   begin
      case V.State is
         when Accepted            => return "ok";
         when Unvalidatable_Input => return "unvalidatable";
         when Too_Large           => return "too_large";
         when Refused =>
            declare
               S : Unbounded_String := To_Unbounded_String ("refuse:");
            begin
               for I in 1 .. V.Reasons.Count loop
                  if I > 1 then
                     Append (S, ",");
                  end if;
                  Append (S, Rule'Image (V.Reasons.Items (I)));
               end loop;
               return To_String (S);
            end;
      end case;
   end Describe;

   --  ---- ISO product (dates x seps x times x tzs, in that nesting order) ----------

   type Axis is array (1 .. 40) of Unbounded_String;
   Dates, Seps, Times, Tzs : Axis;
   N_Dates, N_Seps, N_Times, N_Tzs : Natural := 0;
   Iso_Bits : Unbounded_String;

   procedure Read_Axis (Line : String) is
      Name : constant String := Field (Line, 2);
      N    : constant Positive := Field_Count (Line);
      procedure Fill (A : in out Axis; Count : out Natural) is
      begin
         Count := N - 2;
         for K in 1 .. Count loop
            A (K) := To_Unbounded_String (Unescape (Field (Line, K + 2)));
         end loop;
      end Fill;
   begin
      if Name = "dates" then Fill (Dates, N_Dates);
      elsif Name = "seps" then Fill (Seps, N_Seps);
      elsif Name = "times" then Fill (Times, N_Times);
      elsif Name = "tzs" then Fill (Tzs, N_Tzs);
      else raise Program_Error with "unknown ISO axis " & Name;
      end if;
   end Read_Axis;

   procedure Run_Iso_Product is
      Bits : constant String := To_String (Iso_Bits);
      Idx  : Natural := 0;
   begin
      for D in 1 .. N_Dates loop
         for S in 1 .. N_Seps loop
            for T in 1 .. N_Times loop
               for Z in 1 .. N_Tzs loop
                  Idx := Idx + 1;
                  declare
                     Str : constant String :=
                       To_String (Dates (D) & Seps (S) & Times (T) & Tzs (Z));
                     Got : constant Boolean := Event_Text.Timestamp_Ok (Str);
                  begin
                     Report (K_Iso, Got = (Bits (Bits'First + Idx - 1) = '1'),
                             "iso #" & Natural'Image (Idx) & " '" & Str & "'");
                  end;
               end loop;
            end loop;
         end loop;
      end loop;
      if Idx /= Bits'Length then
         raise Program_Error with "ISO product size differs from ISO_BITS";
      end if;
   end Run_Iso_Product;

   --  ---- main loop --------------------------------------------------------------

   File     : File_Type;
   Path     : constant String :=
     (if Ada.Command_Line.Argument_Count >= 1 then Ada.Command_Line.Argument (1) else "vectors.tsv");
   In_Event : Boolean := False;
   Ev_Id    : Unbounded_String;
   Ev_Want  : Unbounded_String;
   Ev_Over  : Boolean := False;
   Started  : constant Ada.Calendar.Time := Ada.Calendar.Clock;

begin
   Open (File, In_File, Path);
   while not End_Of_File (File) loop
      declare
         Line : constant String := Get_Line (File);
         Tag  : constant String := Field (Line, 1);
      begin
         if Line'Length = 0 or else Line (Line'First) = '#' then
            null;
         elsif In_Event and then Tag = "F" then
            declare
               Scope : constant String := Field (Line, 2);
               Key   : constant String := Unescape (Field (Line, 3));
               Kind  : constant String := Field (Line, 4);
               Val   : constant String := Field (Line, 5);
            begin
               if Scope = "top" then
                  Add_Entry (Cur.Top, Key, Kind, Val, Ev_Over);
               elsif Scope = "trace" then
                  Add_Entry (Cur.Trace, Key, Kind, Val, Ev_Over);
               elsif Scope = "actor" then
                  Add_Entry (Cur.Actor, Key, Kind, Val, Ev_Over);
               else
                  raise Program_Error with "unknown scope " & Scope;
               end if;
            end;
         elsif In_Event and then Tag = "OVERFLOW" then
            Ev_Over := True;
         elsif Tag = "TAX" then
            Tx.Count := Tx.Count + 1;
            declare
               Dummy : Boolean := False;
            begin
               Set_Text (Tx.Names (Tx.Count), Unescape (Field (Line, 2)), Dummy);
            end;
         elsif Tag = "ROUTE" then
            Routes.Count := Routes.Count + 1;
            declare
               Dummy : Boolean := False;
            begin
               Set_Text (Routes.Items (Routes.Count).Name, Unescape (Field (Line, 2)), Dummy);
            end;
            Routes.Items (Routes.Count).Business := Field (Line, 3) = "1";
            Routes.Items (Routes.Count).Ai := Field (Line, 4) = "1";
         elsif Tag = "EV" then
            In_Event := True;
            Cur := Blank;
            Ev_Over := False;
            Ev_Id := To_Unbounded_String (Field (Line, 2) & " (" & Field (Line, 3) & ")");
            Ev_Want := To_Unbounded_String (Field (Line, 4));
         elsif Tag = "END" then
            Cur.Overflow := Ev_Over;
            declare
               Got : constant String := Describe (Validate (Cur, Tx));
               Want : constant String := To_String (Ev_Want);
            begin
               Report (K_Event, Got = Want,
                       "event " & To_String (Ev_Id) & " want " & Want & " got " & Got);
            end;
            In_Event := False;
         elsif Tag = "UUID" then
            declare
               S : constant String := Unescape (Field (Line, 2));
               Want : constant Boolean := Field (Line, 3) = "1";
            begin
               Report (K_Uuid, S'Length <= Max_Text and then Event_Text.Uuid_Ok (S) = Want,
                       "uuid '" & S & "'");
            end;
         elsif Tag = "ISO" then
            declare
               S : constant String := Unescape (Field (Line, 2));
               Want : constant Boolean := Field (Line, 3) = "1";
            begin
               Report (K_Iso, S'Length <= Max_Text and then Event_Text.Timestamp_Ok (S) = Want,
                       "iso '" & S & "'");
            end;
         elsif Tag = "ISO_AXIS" then
            Read_Axis (Line);
         elsif Tag = "ISO_BITS" then
            Iso_Bits := To_Unbounded_String (Field (Line, 2));
            Run_Iso_Product;
         elsif Tag = "ROUTEQ" then
            declare
               Name : constant String := Unescape (Field (Line, 2));
               D    : constant Event_Routes.Destinations := Event_Routes.Lookup (Routes, Name);
               Ok   : constant Boolean :=
                 D.Registered = (Field (Line, 3) = "1")
                 and then D.Business = (Field (Line, 4) = "1")
                 and then D.Ai = (Field (Line, 5) = "1");
            begin
               Report (K_Route, Ok, "route '" & Name & "'");
            end;
         else
            raise Program_Error with "unknown vector tag " & Tag;
         end if;
      end;
   end loop;
   Close (File);

   declare
      All_Ok : Boolean := True;
      Millis : constant Natural :=
        Natural (Float (Ada.Calendar."-" (Ada.Calendar.Clock, Started)) * 1000.0);
   begin
      for K in Kind_Id loop
         Put_Line (Kind_Id'Image (K) & ": " & Natural'Image (Passed (K)) & " /" & Natural'Image (Total (K)));
         if Passed (K) /= Total (K) or else Total (K) = 0 then
            All_Ok := False;
         end if;
      end loop;
      Put_Line ("replay time ms:" & Natural'Image (Millis));
      if All_Ok then
         Put_Line ("ALL VECTORS PASSED");
      else
         Put_Line ("VECTORS FAILED");
         Ada.Command_Line.Set_Exit_Status (Ada.Command_Line.Failure);
      end if;
   end;
end Vector_Driver;
