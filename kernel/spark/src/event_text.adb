package body Event_Text with SPARK_Mode is

   NUL : constant Character := Character'Val (0);

   ---------------------------------------------------------------------------
   --  Working buffer (fixed size, on the stack)
   ---------------------------------------------------------------------------

   subtype Work_Length is Natural range 0 .. Max_Work;

   type Work_Text is record
      Len  : Work_Length := 0;
      Data : String (1 .. Max_Work) := (others => ' ');
   end record;

   function Matches_At (S : String; I : Positive; Pat : String) return Boolean is
     (I - 1 + Pat'Length <= S'Last and then S (I .. I - 1 + Pat'Length) = Pat)
   with Pre => S'First = 1 and then S'Last in 0 .. Max_Work and then I <= Max_Work
               and then Pat'First = 1 and then Pat'Length in 1 .. 8;

   --  Src with every non-overlapping occurrence of Pat removed, scanning left to right
   --  (Python str.replace(Pat, "")).
   function Remove_All (Src : String; Pat : String) return Work_Text
   with Pre  => Src'First = 1 and then Src'Last in 0 .. Max_Work
                and then Pat'First = 1 and then Pat'Length in 1 .. 8,
        Post => Remove_All'Result.Len <= Src'Length
   is
      Acc : Work_Text;
      I   : Positive := 1;
   begin
      while I <= Src'Last loop
         pragma Loop_Invariant (Acc.Len <= I - 1);
         pragma Loop_Invariant (Acc.Len <= Src'Last);
         pragma Loop_Variant (Increases => I);
         if Matches_At (Src, I, Pat) then
            I := I + Pat'Length;
         else
            Acc.Len := Acc.Len + 1;
            Acc.Data (Acc.Len) := Src (I);
            I := I + 1;
         end if;
      end loop;
      return Acc;
   end Remove_All;

   function Strip_Hyphens (Src : String) return Work_Text
   with Pre  => Src'First >= 1 and then Src'Last in 0 .. Max_Work,
        Post => Strip_Hyphens'Result.Len <= Src'Length
   is
      Acc : Work_Text;
   begin
      for I in Src'Range loop
         pragma Loop_Invariant (Acc.Len <= I - Src'First);
         if Src (I) /= '-' then
            Acc.Len := Acc.Len + 1;
            Acc.Data (Acc.Len) := Src (I);
         end if;
      end loop;
      return Acc;
   end Strip_Hyphens;

   --  Src with every 'Z' replaced by "+00:00" (Python str.replace("Z", "+00:00")).
   function Replace_Z (Src : String) return Work_Text
   with Pre  => Src'First = 1 and then Src'Last in 0 .. Max_Text,
        Post => Replace_Z'Result.Len <= 6 * Src'Length
   is
      Acc : Work_Text;
   begin
      for I in 1 .. Src'Last loop
         pragma Loop_Invariant (Acc.Len <= 6 * (I - 1));
         if Src (I) = 'Z' then
            Acc.Data (Acc.Len + 1 .. Acc.Len + 6) := "+00:00";
            Acc.Len := Acc.Len + 6;
         else
            Acc.Len := Acc.Len + 1;
            Acc.Data (Acc.Len) := Src (I);
         end if;
      end loop;
      return Acc;
   end Replace_Z;

   ---------------------------------------------------------------------------
   --  Event type pattern
   ---------------------------------------------------------------------------

   function Event_Type_Shape_Ok (S : String) return Boolean is
      Last    : constant Natural := Kept_Last (S);
      Segment : Natural range 0 .. 2 := 0;
      Seg_Len : Natural range 0 .. Max_Text := 0;
   begin
      for I in 1 .. Last loop
         pragma Loop_Invariant (I - 1 >= 2 * Segment + Seg_Len);
         pragma Loop_Invariant
           (for all J in 1 .. I - 1 => S (J) in 'a' .. 'z' | '_' | '.');
         declare
            C : constant Character := S (I);
         begin
            if C = '.' then
               if Seg_Len = 0 or else Segment = 2 then
                  return False;
               end if;
               Segment := Segment + 1;
               Seg_Len := 0;
            elsif C in 'a' .. 'z' or else (C = '_' and then Segment > 0) then
               Seg_Len := Seg_Len + 1;
            else
               return False;
            end if;
         end;
      end loop;
      return Segment = 2 and then Seg_Len > 0;
   end Event_Type_Shape_Ok;

   ---------------------------------------------------------------------------
   --  int(s, 16)
   ---------------------------------------------------------------------------

   function Is_Space (C : Character) return Boolean is
     (C = ' ' or else C in Character'Val (9) .. Character'Val (13));

   function Is_Hex (C : Character) return Boolean is
     (C in '0' .. '9' | 'a' .. 'f' | 'A' .. 'F');

   function Int16_Ok (S : String) return Boolean is
      Lo : Natural := 1;
      Hi : Natural := S'Last;
   begin
      while Lo <= Hi and then Is_Space (S (Lo)) loop
         pragma Loop_Invariant (Lo >= 1 and then Lo <= Hi);
         pragma Loop_Variant (Increases => Lo);
         Lo := Lo + 1;
      end loop;
      while Hi >= Lo and then Is_Space (S (Hi)) loop
         pragma Loop_Invariant (Hi >= Lo and then Hi <= S'Last);
         pragma Loop_Variant (Decreases => Hi);
         Hi := Hi - 1;
      end loop;
      if Lo <= Hi and then S (Lo) in '+' | '-' then
         Lo := Lo + 1;
      end if;
      if Lo < Hi and then S (Lo) = '0' and then S (Lo + 1) in 'x' | 'X' then
         Lo := Lo + 2;
         if Lo <= Hi and then S (Lo) = '_' then
            Lo := Lo + 1;
         end if;
      end if;
      if Lo > Hi then
         return False;
      end if;
      if S (Lo) = '_' or else S (Hi) = '_' then
         return False;
      end if;
      for I in Lo .. Hi loop
         if S (I) = '_' then
            if I < Hi and then S (I + 1) = '_' then
               return False;
            end if;
         elsif not Is_Hex (S (I)) then
            return False;
         end if;
      end loop;
      return True;
   end Int16_Ok;

   ---------------------------------------------------------------------------
   --  uuid.UUID(s)
   ---------------------------------------------------------------------------

   function Uuid_Ok (S : String) return Boolean is
      A  : constant Work_Text := Remove_All (S, "urn:");
      B  : constant Work_Text := Remove_All (A.Data (1 .. A.Len), "uuid:");
      Lo : Natural := 1;
      Hi : Natural := B.Len;
   begin
      --  str.strip("{}")
      while Lo <= Hi and then B.Data (Lo) in '{' | '}' loop
         pragma Loop_Invariant (Lo >= 1 and then Lo <= Hi);
         pragma Loop_Variant (Increases => Lo);
         Lo := Lo + 1;
      end loop;
      while Hi >= Lo and then B.Data (Hi) in '{' | '}' loop
         pragma Loop_Invariant (Hi >= Lo and then Hi <= B.Len);
         pragma Loop_Variant (Decreases => Hi);
         Hi := Hi - 1;
      end loop;
      declare
         C : constant Work_Text := Strip_Hyphens (B.Data (Lo .. Hi));
      begin
         return C.Len = 32 and then Int16_Ok (C.Data (1 .. 32));
      end;
   end Uuid_Ok;

   ---------------------------------------------------------------------------
   --  datetime.fromisoformat (CPython 3.11+), calendar dates only
   ---------------------------------------------------------------------------

   --  The byte at offset I, or NUL past the end, as the C parser reads its
   --  NUL-terminated string.
   function At_Pos (T : String; I : Natural) return Character is
     (if I < T'Length then T (T'First + I) else NUL)
   with Pre => T'First = 1 and then T'Last in 0 .. Max_Work;

   function Is_Digit (C : Character) return Boolean is (C in '0' .. '9');

   function Digit_Val (C : Character) return Natural is
     (Character'Pos (C) - Character'Pos ('0'))
   with Pre  => Is_Digit (C),
        Post => Digit_Val'Result <= 9;

   type Read_Result is record
      Ok    : Boolean;
      Value : Natural range 0 .. 9999;
   end record;

   function Read2 (T : String; I : Natural) return Read_Result
   with Pre  => T'First = 1 and then T'Last in 0 .. Max_Work and then I <= 2 * Max_Work,
        Post => (if Read2'Result.Ok
                 then I + 1 < T'Length and then Read2'Result.Value <= 99)
   is
      A : constant Character := At_Pos (T, I);
      B : constant Character := At_Pos (T, I + 1);
   begin
      if Is_Digit (A) and then Is_Digit (B) then
         return (Ok => True, Value => Digit_Val (A) * 10 + Digit_Val (B));
      else
         return (Ok => False, Value => 0);
      end if;
   end Read2;

   function Read4 (T : String; I : Natural) return Read_Result
   with Pre  => T'First = 1 and then T'Last in 0 .. Max_Work and then I <= 2 * Max_Work,
        Post => (if Read4'Result.Ok then I + 3 < T'Length)
   is
      A : constant Character := At_Pos (T, I);
      B : constant Character := At_Pos (T, I + 1);
      C : constant Character := At_Pos (T, I + 2);
      D : constant Character := At_Pos (T, I + 3);
   begin
      if Is_Digit (A) and then Is_Digit (B) and then Is_Digit (C) and then Is_Digit (D) then
         return (Ok    => True,
                 Value => Digit_Val (A) * 1000 + Digit_Val (B) * 100
                          + Digit_Val (C) * 10 + Digit_Val (D));
      else
         return (Ok => False, Value => 0);
      end if;
   end Read4;

   --  N characters from offset I are all ASCII digits (the value is not needed).
   function All_Digits (T : String; I : Natural; N : Natural) return Boolean
   with Pre => T'First = 1 and then T'Last in 0 .. Max_Work
               and then I <= 2 * Max_Work and then N <= 6
   is
   begin
      for K in 0 .. N - 1 loop
         if not Is_Digit (At_Pos (T, I + K)) then
            return False;
         end if;
      end loop;
      return True;
   end All_Digits;

   subtype Two_Digits is Natural range 0 .. 99;

   type Hms is record
      Ok   : Boolean;
      Rest : Boolean;   --  characters remain after the time
      H    : Two_Digits;
      M    : Two_Digits;
      S    : Two_Digits;
   end record;

   Bad_Hms : constant Hms := (Ok => False, Rest => False, H => 0, M => 0, S => 0);

   --  parse_hh_mm_ss_ff over T[Start .. Stop): HH[:MM[:SS[.fff]]] or the basic HHMMSS form.
   function Parse_Hms (T : String; Start : Natural; Stop : Natural) return Hms
   with Pre => T'First = 1 and then T'Last in 0 .. Max_Work
               and then Start <= Stop and then Stop <= T'Length
   is
      P       : Natural := Start;
      H       : Two_Digits := 0;
      M       : Two_Digits := 0;
      S       : Two_Digits := 0;
      Has_Sep : Boolean := True;
      Frac    : Boolean := False;   --  a fractional part follows
   begin
      for I in 0 .. 2 loop
         pragma Loop_Invariant (P <= Stop);
         if not Frac then
            declare
               V : constant Read_Result := Read2 (T, P);
               C : Character;
            begin
               if not V.Ok then
                  return Bad_Hms;
               end if;
               case I is
                  when 0      => H := V.Value;
                  when 1      => M := V.Value;
                  when others => S := V.Value;
               end case;
               P := P + 2;
               C := At_Pos (T, P);
               P := P + 1;
               if I = 0 then
                  Has_Sep := C = ':';
               end if;
               if P >= Stop then
                  return (Ok => True, Rest => C /= NUL, H => H, M => M, S => S);
               elsif Has_Sep and then C = ':' then
                  null;
               elsif C = '.' or else C = ',' then
                  Frac := True;
               elsif not Has_Sep then
                  P := P - 1;
               else
                  return Bad_Hms;
               end if;
            end;
         end if;
      end loop;
      declare
         To_Parse : constant Natural := Natural'Min (Stop - P, 6);
      begin
         if not All_Digits (T, P, To_Parse) then
            return Bad_Hms;
         end if;
         P := P + To_Parse;
         while Is_Digit (At_Pos (T, P)) loop
            pragma Loop_Invariant (P <= T'Length);
            pragma Loop_Variant (Decreases => T'Length - P);
            P := P + 1;
         end loop;
         return (Ok => True, Rest => At_Pos (T, P) /= NUL, H => H, M => M, S => S);
      end;
   end Parse_Hms;

   function Is_Leap (Y : Natural) return Boolean is
     (Y mod 4 = 0 and then (Y mod 100 /= 0 or else Y mod 400 = 0));

   function Days_In_Month (Y : Natural; M : Natural) return Natural is
     (case M is
         when 1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
         when 4 | 6 | 9 | 11               => 30,
         when others                       => (if Is_Leap (Y) then 29 else 28));

   --  YYYY-MM-DD (Extended) or YYYYMMDD, a real calendar date, year 1 .. 9999.
   function Date_Ok (T : String; Extended : Boolean) return Boolean
   with Pre  => T'First = 1 and then T'Last in 0 .. Max_Work,
        Post => (if Date_Ok'Result
                 then T'Length >= (if Extended then 10 else 8))
   is
      Month_At : constant Natural := (if Extended then 5 else 4);
      Day_At   : constant Natural := (if Extended then 8 else 6);
      Y        : constant Read_Result := Read4 (T, 0);
      Mo       : constant Read_Result := Read2 (T, Month_At);
      Dy       : constant Read_Result := Read2 (T, Day_At);
   begin
      return Y.Ok and then Mo.Ok and then Dy.Ok
        and then (not Extended or else At_Pos (T, 7) = '-')
        and then Y.Value >= 1
        and then Mo.Value in 1 .. 12
        and then Dy.Value in 1 .. Days_In_Month (Y.Value, Mo.Value);
   end Date_Ok;

   --  First offset at or after From holding 'Z', '+' or '-', or T'Length if there is none.
   function Find_Tz (T : String; From : Natural) return Natural
   with Pre  => T'First = 1 and then T'Last in 0 .. Max_Work and then From <= T'Length,
        Post => Find_Tz'Result in From .. T'Length
   is
      I : Natural := From;
   begin
      while I < T'Length and then At_Pos (T, I) not in 'Z' | '+' | '-' loop
         pragma Loop_Invariant (I >= From and then I < T'Length);
         pragma Loop_Variant (Increases => I);
         I := I + 1;
      end loop;
      return I;
   end Find_Tz;

   function Iso_Ok (T : String) return Boolean is
      Len      : constant Natural := T'Length;
      Sep      : Natural;
      Extended : Boolean;
   begin
      for I in T'Range loop
         if Character'Pos (T (I)) >= 128 then
            return False;
         end if;
      end loop;
      case At_Pos (T, 4) is
         when '-' =>
            if At_Pos (T, 5) = 'W' then
               return False;
            end if;
            Sep      := 10;
            Extended := True;
         when 'W' =>
            return False;
         when others =>
            Sep      := 8;
            Extended := False;
      end case;
      if not Date_Ok (T, Extended) then
         return False;
      end if;
      if Len <= Sep then
         return Len = Sep;
      end if;
      declare
         TStart : constant Natural := Sep + 1;
      begin
         if TStart >= Len then
            return False;
         end if;
         declare
            Tz : constant Natural := Find_Tz (T, TStart);
            A  : constant Hms := Parse_Hms (T, TStart, Tz);
         begin
            if not A.Ok or else A.H > 23 or else A.M > 59 or else A.S > 59 then
               return False;
            end if;
            if Tz >= Len then
               return not A.Rest;
            end if;
            declare
               B : constant Hms := Parse_Hms (T, Tz + 1, Len);
            begin
               --  A zone offset must lie strictly inside one day.
               return B.Ok and then not B.Rest
                 and then B.H * 3600 + B.M * 60 + B.S < 86_400;
            end;
         end;
      end;
   end Iso_Ok;

   function Timestamp_Ok (S : String) return Boolean is
      R : constant Work_Text := Replace_Z (S);
   begin
      return Iso_Ok (R.Data (1 .. R.Len));
   end Timestamp_Ok;

end Event_Text;
