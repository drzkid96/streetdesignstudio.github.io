;;; DYNBUILD.lsp  ·  Street Design Studio dynamic blocks (v6, plan revision 2)
;;;
;;; Unzip DYNBUILD.zip into one folder, open DYNAMIC-SOURCE.dwg, APPLOAD this file, then run:
;;;   DYNTEST    builds four samples (continental crosswalk, lane word, loop detector, signal standard)
;;;   DYNBUILD   builds every family listed in the drawing
;;;   DYNONE     builds one family by name
;;; Each run writes DYNBUILD.log beside the drawing, one PASS or FAIL line per family.
;;; Save the drawing as DYNAMIC-LIBRARY.dwg and send it back with the log.
;;;
;;;   DYNSWAP    in any plan drawing: replaces the static blocks listed in DYNAMIC-FAMILY-MAP.csv with
;;;              the dynamic block, at the same point, rotation, scale and layer, in the right state.
;;;              It asks once for DYNAMIC-LIBRARY.dwg. Writes DYNSWAP.log beside the drawing.
;;;
;;; What each family gets (all about the base point at 0,0):
;;;   - Families from the LA plan drawings keep their master block as drawn (states, flips, stretches,
;;;     setbacks). The other members are added as new visibility states.
;;;   - Other families: one visibility state per member, a rotation grip at the base point.
;;;   - Crosswalks and the green bike crossing: a length grip repeats the bars or dashes, a width grip
;;;     sets the crosswalk or lane width. Continental (2 ft bar, 3 ft gap) is the default crosswalk.
;;;   - Markings carry their condition by layer, so they have no condition states.
;;;   - The block description names the standard (Properties, Insert dialog).

(vl-load-com)

;; ---------------------------------------------------------------- utilities
(defun sss:log (msg)
  (princ (strcat "\nDYN: " msg))
  (if *sss-log* (write-line msg *sss-log*))
  msg)

(defun sss:finish (/ n)
  ;; answer any prompt a release adds (grip counts, action locations) with its default
  (setq n 0)
  (while (and (> (getvar "CMDACTIVE") 0) (< n 12))
    (command "")
    (setq n (1+ n)))
  n)

(defun sss:cmd (args / r n)
  (setq r (vl-catch-all-apply 'vl-cmdf args))
  (setq n (sss:finish))
  (cond ((vl-catch-all-error-p r)
         (sss:log (strcat "    error in " (vl-princ-to-string (car args)) ": " (vl-catch-all-error-message r)))
         nil)
        ((not r) (sss:log (strcat "    " (vl-princ-to-string (car args)) " was refused")) nil)
        (t (if (> n 0) (sss:log (strcat "    " (car args) ": " (itoa n) " extra prompt(s) took the default")))
           t)))

(defun sss:layer (name)
  (if (not (tblsearch "LAYER" name))
    (entmake (list '(0 . "LAYER") '(100 . "AcDbSymbolTableRecord") '(100 . "AcDbLayerTableRecord")
                   (cons 2 name) '(70 . 0) '(62 . 7) '(6 . "Continuous"))))
  name)

(defun sss:wild (s)
  ;; escape wildcard characters for a selection filter
  (vl-list->string
    (apply 'append (mapcar '(lambda (c) (if (member c '(35 64 46 42 63 126 91 93 96 44)) (list 96 c) (list c)))
                           (vl-string->list s)))))

(defun sss:sel (flt / ss)
  ;; objects in the current space (the Block Editor included) matching a filter
  (cond ((setq ss (ssget "_A" flt)) ss)
        ((setq ss (ssget "_X" flt)) ss)
        (t nil)))

(defun sss:ss+ (a b / i)
  (cond ((null a) b) ((null b) a)
        (t (setq i 0) (repeat (sslength b) (ssadd (ssname b i) a) (setq i (1+ i))) a)))

;; the parameter a BPARAMETER call just made: the new Block Editor object whose type names a parameter.
;; Block Editor objects live inside the block, so the search uses the editor's own space ("_A"), not "_X".
(defun sss:ents (/ ss i out)
  (setq out '())
  (if (setq ss (ssget "_A"))
    (progn (setq i 0) (repeat (sslength ss) (setq out (cons (ssname ss i) out) i (1+ i)))))
  out)

(defun sss:param (before / found)
  (foreach e (sss:ents)
    (if (and (not (member e before)) (wcmatch (strcase (cdr (assoc 0 (entget e)))) "*PARAMETER*"))
      (setq found e)))
  (if (null found) (sss:log "    WARN parameter not found after BPARAMETER"))
  found)

(defun sss:make-param (args / before)
  (setq before (sss:ents))
  (sss:cmd args)
  (sss:param before))

;; one build step: an error is logged and the build goes on, so the block is always saved
(defun sss:step (label fn / r)
  (setq r (vl-catch-all-apply fn nil))
  (if (vl-catch-all-error-p r)
    (progn (sss:log (strcat "    STEP " label " stopped: " (vl-catch-all-error-message r))) (sss:finish) nil)
    r))

;; ---------------------------------------------------------------- family list
(defun sss:dict ()
  (cdr (assoc -1 (dictsearch (namedobjdict) "DYN_FAMILIES"))))

(defun sss:read (d key / x out st)
  ;; one family XRECORD -> assoc list; states as (name block lines spacing scale)
  (if (setq x (dictsearch d key))
    (progn
      (foreach g x
        (cond ((= (car g) 300) (if st (setq out (cons (cons 'state (reverse st)) out))) (setq st (list (cdr g))))
              ((and st (member (car g) '(3 4 42 43))) (setq st (cons (cdr g) st)))
              ((member (car g) '(1 2 70 40 71 10 11 41 72 12 73 13 301 302 303)) (setq out (cons g out)))))
      (if st (setq out (cons (cons 'state (reverse st)) out)))
      (reverse out))))

(defun sss:families (/ d i key out f)
  (if (null (setq d (sss:dict))) (progn (sss:log "No DYN_FAMILIES list: open DYNAMIC-SOURCE.dwg first.") nil)
    (progn
      (setq i 0)
      (while (setq f (sss:read d (setq key (strcat "F" (substr (itoa (+ 1000 i)) 2)))))
        (setq out (cons f out) i (1+ i)))
      (reverse out))))

(defun sss:get (f k) (cdr (assoc k f)))
(defun sss:states (f / out) (foreach g f (if (eq (car g) 'state) (setq out (cons (cdr g) out)))) (reverse out))

;; ---------------------------------------------------------------- build one family
(defun sss:place (blk tag / e)
  (sss:place-at blk tag 1.0))

(defun sss:place-at (blk tag k)
  (entmake (list '(0 . "INSERT") (cons 2 blk) (cons 8 tag) '(10 0.0 0.0 0.0) (cons 41 k) (cons 42 k) (cons 43 k) '(50 . 0.0)))
  (entlast))

(defun sss:explode-into (blk tag / e objs out)
  ;; full-length lines are exploded once so the stretch action can move their far ends
  (setq e (sss:place blk tag) out (ssadd))
  (setq objs (vl-catch-all-apply 'vlax-invoke (list (vlax-ename->vla-object e) 'Explode)))
  (entdel e)
  (if (not (vl-catch-all-error-p objs))
    (foreach o objs (vla-put-Layer o tag) (ssadd (vlax-vla-object->ename o) out)))
  out)

(defun sss:build-new (f / name states n r fx sp len axis made i tag st e ss all lin wid w rot flp vis
                    spacings ok slot scale obj props names allowed nvis want)
  (setq name (sss:get f 1) states (sss:states f) n (length states)
        r (sss:get f 40) len (sss:get f 12) axis (sss:get f 73) slot (sss:get f 11) scale (sss:get f 41))
  (sss:bclose-discard)                     ; never start a family inside the Block Editor
  (sss:log (strcat "family " name " (" (itoa n) " states)"))
  (setvar "INSUNITS" (sss:get f 70))
  ;; 1. place every state at the base point, each on its own temporary layer
  (setq made (ssadd) i 0)
  (foreach st states            ; st = (name block lines spacing)
    (setq i (1+ i) tag (sss:layer (strcat "DYN$STATE$" (itoa i))))
    (sss:layer (strcat tag "$L"))
    (sss:layer (strcat tag "$U"))
    (if (/= (cadr st) "")
      (if (= (sss:get f 72) 1)
        (sss:ss+ made (sss:explode-into (cadr st) (strcat tag "$U")))   ; array units: plain geometry
        (ssadd (sss:place-at (cadr st) tag (if (nth 4 st) (nth 4 st) 1.0)) made)))
    (if (/= (caddr st) "") (sss:ss+ made (sss:explode-into (caddr st) (strcat tag "$L")))))
  (if (= (sslength made) 0) (progn (sss:log "  FAIL nothing to place") (exit)))
  ;; 2. the block itself
  (if (tblsearch "BLOCK" name)
    (sss:cmd (list "_.-BLOCK" name "_Y" "0,0" made ""))
    (sss:cmd (list "_.-BLOCK" name "0,0" made "")))
  (if (not (tblsearch "BLOCK" name)) (progn (sss:log "  FAIL block was not created") (exit)))
  ;; 3. parameters and actions in the Block Editor
  (sss:cmd (list "_.-BEDIT" name))
  (if (/= (getvar "BLOCKEDITOR") 1) (progn (sss:log "  FAIL the Block Editor did not open") (exit)))
  (command "_.ZOOM" "_E")
  (setq all (sss:sel '((-4 . "<OR") (8 . "DYN$STATE$*") (-4 . "OR>"))))
  ;; length grip and arrays (crosswalks, bike crossings)
  (if (= (sss:get f 72) 1)
    (sss:step "length" '(lambda ()
      (setq lin (sss:make-param (list "_.BPARAMETER" "_Linear" '(0.0 0.0 0.0) len
                     (if (= axis 0) (list (/ (car len) 2.0) (- (* 2.0 r)) 0.0) (list (- (* 2.0 r)) (/ (cadr len) 2.0) 0.0))
                     "1")))
      (setq sp 0.0)
      (foreach st states (if (> (cadddr st) 0) (setq sp (cadddr st))))
      (if (and lin (> sp 0) (setq ss (sss:sel '((8 . "DYN$STATE$*$U")))))
        (sss:cmd (list "_.BACTIONTOOL" "_Array" lin ss "" (rtos sp 2 4))))
      (if (and lin (setq ss (sss:sel '((8 . "DYN$STATE$*$L")))))
        (sss:cmd (list "_.BACTIONTOOL" "_Stretch" lin ""
                       (if (= axis 0) (list (- (car len) 0.5) -2.0 0.0) (list -2.0 (- (cadr len) 0.5) 0.0))
                       (if (= axis 0) (list (+ (car len) 0.5) 14.0 0.0) (list 14.0 (+ (cadr len) 0.5) 0.0))
                       ss "")))
      ;; width grip: across the array. Green bike crossing (array along y): stretches the dash and moves the
      ;; far edge line. Crosswalks (array along x): stretches the bars and moves the far line.
      (if (> (car (sss:get f 13)) 0)
        (progn
          (setq w (car (sss:get f 13)))
          (if (= axis 0)
            (progn
              (setq wid (sss:make-param (list "_.BPARAMETER" "_Linear" '(0.0 0.0 0.0) (list 0.0 w 0.0) (list (- (* 1.5 r)) (/ w 2.0) 0.0) "1")))
              (if (and wid (setq ss (sss:sel '((8 . "DYN$STATE$*")))))
                (sss:cmd (list "_.BACTIONTOOL" "_Stretch" wid "" (list -1.0 (- w 1.25) 0.0) (list (+ (car len) 1.0) (+ w 0.5) 0.0) ss ""))))
            (progn
              (setq wid (sss:make-param (list "_.BPARAMETER" "_Linear" '(0.0 0.0 0.0) (list w 0.0 0.0) (list (/ w 2.0) (- (* 1.5 r)) 0.0) "1")))
              (if (and wid (setq ss (sss:sel '((8 . "DYN$STATE$*$U")))))
                (sss:cmd (list "_.BACTIONTOOL" "_Stretch" wid "" (list (- w 0.5) -1.0 0.0) (list (+ w 0.5) 3.0 0.0) ss "")))))))
      t)))
  ;; flip about the lane center (lane arrows)
  (if (= (sss:get f 71) 1)
    (sss:step "flip" '(lambda ()
      (setq fx (car (sss:get f 10)))
      (setq flp (sss:make-param (list "_.BPARAMETER" "_Flip" (list fx 0.0 0.0) (list fx (* 2.0 r) 0.0) (list (+ fx r) (* 2.5 r) 0.0))))
      (if flp (sss:cmd (list "_.BACTIONTOOL" "_Flip" flp all "")))
      t)))
  ;; rotation about the base point: geometry plus the length and flip grips
  (sss:step "rotation" '(lambda ()
    (setq rot (sss:make-param (list "_.BPARAMETER" "_Rotation" '(0.0 0.0 0.0) (list r 0.0 0.0) "0" (list (* 1.4 r) (* 1.4 r) 0.0))))
    (setq ss (sss:ss+ (ssadd) all))
    (if lin (ssadd lin ss))
    (if wid (ssadd wid ss))
    (if flp (ssadd flp ss))
    (if rot (sss:cmd (list "_.BACTIONTOOL" "_Rotate" rot ss "")))
    t))
  ;; visibility last, so every grip shows in every state
  (if (> n 1)
    (sss:step "visibility" '(lambda ()
      (sss:cmd (list "_.BPARAMETER" "_Visibility" (list 0.0 (- (* 1.5 r)) 0.0) "1"))
      (setq i 0)
      (foreach st states
        (setq i (1+ i) tag (strcat "DYN$STATE$" (itoa i)))
        (sss:cmd (list "_.-BVSTATE" "_New" (car st) "_Hide"))
        (setq ss (sss:state-set tag))
        (foreach p (list lin wid flp rot) (if p (setq ss (if ss (ssadd p ss) (ssadd p)))))
        (if ss (sss:cmd (list "_.BVSHOW" ss "" "_Current"))
          (sss:log (strcat "  WARN state " (car st) " has no objects"))))
      (sss:cmd (list "_.-BVSTATE" "_Set" (car (car states))))
      (sss:cmd (list "_.-BVSTATE" "_Delete" "VisibilityState0"))
      t)))
  ;; temporary layers back to 0
  (if (setq ss (sss:sel '((8 . "DYN$STATE$*")))) (sss:cmd (list "_.CHPROP" ss "" "_LA" "0" "")))
  (sss:cmd (list "_.BSAVE"))
  (sss:cmd (list "_.BCLOSE"))
  (if (= (getvar "BLOCKEDITOR") 1) (progn (sss:bclose-discard) (sss:log "  FAIL the Block Editor would not close") (exit)))
  (vl-catch-all-apply 'vla-put-Comments
    (list (vla-item (vla-get-Blocks (vla-get-ActiveDocument (vlax-get-acad-object))) name) (sss:get f 301)))
  ;; 4. self-check on an inserted copy at the review slot
  (setq obj (vl-catch-all-apply 'vla-InsertBlock
              (list (vla-get-ModelSpace (vla-get-ActiveDocument (vlax-get-acad-object)))
                    (vlax-3d-point slot) name scale scale scale 0.0)))
  (if (vl-catch-all-error-p obj)
    (sss:log (strcat "  FAIL could not insert " name))
    (progn
      (setq props (vlax-invoke obj 'GetDynamicBlockProperties) names '() nvis 0)
      (foreach p props
        (setq names (cons (vla-get-PropertyName p) names))
        (if (wcmatch (strcase (vla-get-PropertyName p)) "VISIBILITY*")
          (setq allowed (vlax-get p 'AllowedValues) nvis (length allowed))))
      (setq want (list (if (> n 1) (= nvis n) t)
                       (vl-some '(lambda (s) (wcmatch (strcase s) "ANGLE*")) names)
                       (if (= (sss:get f 72) 1) (vl-some '(lambda (s) (wcmatch (strcase s) "DISTANCE*")) names) t)
                       (if (> (car (sss:get f 13)) 0)
                         (> (length (vl-remove-if-not '(lambda (s) (wcmatch (strcase s) "DISTANCE*")) names)) 1) t)
                       (if (= (sss:get f 71) 1) (vl-some '(lambda (s) (wcmatch (strcase s) "FLIP*")) names) t)))
      (sss:log (strcat (if (vl-every 'eval want) "  PASS " "  FAIL ") name
                       "  visibility " (itoa nvis) "/" (itoa (if (> n 1) n 0))
                       "  properties: " (sss:join (reverse names) ", ")))))
  (sss:cmd (list "_.-PURGE" "_LA" "DYN$STATE$*" "_N"))
  name)

;; ---------------------------------------------------------------- dispatch
(defun sss:build (f)
  (if (/= "" (sss:get f 302)) (sss:extend f) (sss:build-new f)))

;; ---------------------------------------------------------------- masters from the LA plan drawings
;; A master is copied from its own DWG (masters folder beside this drawing) through ObjectDBX, which keeps
;; its dynamic data exactly as drawn.
(defun sss:dbx (/ v)
  (setq v (substr (getvar "ACADVER") 1 2))
  (vla-GetInterfaceObject (vlax-get-acad-object) (strcat "ObjectDBX.AxDbDocument." v)))

(defun sss:copy-block (path blk / dbx src r)
  (if (tblsearch "BLOCK" blk) t
    (progn
      (setq dbx (sss:dbx))
      (setq r (vl-catch-all-apply 'vla-Open (list dbx path)))
      (if (vl-catch-all-error-p r)
        (progn (sss:log (strcat "  could not open " path)) (vlax-release-object dbx) nil)
        (progn
          (setq src (vl-catch-all-apply 'vla-Item (list (vla-get-Blocks dbx) blk)))
          (if (not (vl-catch-all-error-p src))
            (vla-CopyObjects dbx (vlax-safearray-fill (vlax-make-safearray vlax-vbObject '(0 . 0)) (list src))
                             (vla-get-Blocks (vla-get-ActiveDocument (vlax-get-acad-object)))))
          (vlax-release-object dbx)
          (if (tblsearch "BLOCK" blk) t (progn (sss:log (strcat "  " blk " is not in " path)) nil)))))))

(defun sss:geometry ()
  ;; drawing objects in the Block Editor: everything but parameters, grips and actions
  (sss:sel '((-4 . "<NOT") (0 . "*PARAMETER*,*GRIP*,*ACTION*") (-4 . "NOT>"))))

(defun sss:vis-states (blk / obj props out)
  ;; visibility states of a dynamic block, read from a temporary insert
  (setq obj (vla-InsertBlock (vla-get-ModelSpace (vla-get-ActiveDocument (vlax-get-acad-object)))
                             (vlax-3d-point '(0.0 0.0 0.0)) blk 1.0 1.0 1.0 0.0))
  (foreach p (vlax-invoke obj 'GetDynamicBlockProperties)
    (if (wcmatch (strcase (vla-get-PropertyName p)) "VISIBILITY*")
      (setq out (mapcar 'vlax-variant-value (vlax-get p 'AllowedValues)))))
  (vla-Delete obj)
  out)

(defun sss:extend (f / name master path states old new i tag made ss obj props names nvis rot)
  ;; keep the master as drawn; add each other member as a new visibility state; rename to the plain name
  (setq name (sss:get f 1) master (sss:get f 302) states (sss:states f))
  (sss:log (strcat "family " name " (master " master " + " (itoa (length states)) " states)"))
  (setq path (strcat (getvar "DWGPREFIX") "masters\\" (sss:get f 303)))
  (if (not (sss:copy-block path master)) (progn (sss:log "  FAIL master not loaded") (exit)))
  (setvar "INSUNITS" (sss:get f 70))
  (setq old (sss:vis-states master))
  (sss:cmd (list "_.-BEDIT" master))
  (if (/= (getvar "BLOCKEDITOR") 1) (progn (sss:log "  FAIL the Block Editor did not open") (exit)))
  (setq made (sss:geometry))
  ;; a master with no visibility list: its own drawing becomes the first state
  (if (null old)
    (sss:step "visibility" '(lambda ()
      (sss:cmd (list "_.BPARAMETER" "_Visibility" (list 0.0 (- (* 1.5 (sss:get f 40))) 0.0) "1"))
      (sss:cmd (list "_.-BVSTATE" "_Rename" "VisibilityState0" "As drawn"))
      (setq old '("As drawn"))
      t)))
  (setq i 0 new (ssadd))
  (foreach st states
    (setq i (1+ i) tag (sss:layer (strcat "DYN$STATE$" (itoa i))))
    (ssadd (sss:place-at (cadr st) tag (if (nth 4 st) (nth 4 st) 1.0)) new))
  ;; master states hide the new members; each new state shows only its member
  (sss:step "states" '(lambda ()
    (foreach v old
      (sss:cmd (list "_.-BVSTATE" "_Set" v))
      (sss:cmd (list "_.BVHIDE" new "" "_Current")))
    (setq i 0)
    (foreach st states
      (setq i (1+ i))
      (sss:cmd (list "_.-BVSTATE" "_New" (car st) "_Hide"))
      (if (setq ss (sss:sel (list (cons 8 (strcat "DYN$STATE$" (itoa i))))))
        (sss:cmd (list "_.BVSHOW" ss "" "_Current"))))
    (sss:cmd (list "_.-BVSTATE" "_Set" (car old)))
    t))
  ;; a master with no rotation grip gets one over everything
  (if (not (member "ROTATION" (sss:params master)))
    (sss:step "rotation" '(lambda ()
      (setq rot (sss:make-param (list "_.BPARAMETER" "_Rotation" '(0.0 0.0 0.0) (list (sss:get f 40) 0.0 0.0) "0"
                                      (list (* 1.4 (sss:get f 40)) (* 1.4 (sss:get f 40)) 0.0))))
      (if rot (sss:cmd (list "_.BACTIONTOOL" "_Rotate" rot (sss:geometry) "")))
      t))
    (sss:log "  NOTE the master's own grips act on its own states; the added states turn with the block"))
  (if (setq ss (sss:sel '((8 . "DYN$STATE$*")))) (sss:cmd (list "_.CHPROP" ss "" "_LA" "0" "")))
  (sss:cmd (list "_.BSAVE"))
  (sss:cmd (list "_.BCLOSE"))
  (if (= (getvar "BLOCKEDITOR") 1) (progn (sss:bclose-discard) (sss:log "  FAIL the Block Editor would not close") (exit)))
  (if (not (tblsearch "BLOCK" name)) (sss:cmd (list "_.-RENAME" "_Block" master name)))
  (vl-catch-all-apply 'vla-put-Comments
    (list (vla-item (vla-get-Blocks (vla-get-ActiveDocument (vlax-get-acad-object))) name) (sss:get f 301)))
  (setq nvis (length (sss:vis-states name)))
  (sss:log (strcat (if (= nvis (+ (length old) (length states))) "  PASS " "  FAIL ") name
                   "  visibility " (itoa nvis) "/" (itoa (+ (length old) (length states)))))
  (sss:cmd (list "_.-PURGE" "_LA" "DYN$STATE$*" "_N"))
  name)

(defun sss:params (blk / obj out)
  ;; dynamic property names of a block, upper case
  (setq obj (vla-InsertBlock (vla-get-ModelSpace (vla-get-ActiveDocument (vlax-get-acad-object)))
                             (vlax-3d-point '(0.0 0.0 0.0)) blk 1.0 1.0 1.0 0.0))
  (foreach p (vlax-invoke obj 'GetDynamicBlockProperties)
    (setq out (cons (strcase (vla-get-PropertyName p)) out)))
  (vla-Delete obj)
  (if (vl-some '(lambda (n) (wcmatch n "ANGLE*")) out) (cons "ROTATION" out) out))

;; ---------------------------------------------------------------- swap static blocks for dynamic ones
(defun sss:csv-split (line / out cur c)
  (setq out '() cur "")
  (foreach c (vl-string->list line)
    (if (= c 44) (setq out (cons cur out) cur "") (setq cur (strcat cur (chr c)))))
  (reverse (cons cur out)))

(defun sss:read-map (path / fh line rows)
  (if (setq fh (open path "r"))
    (progn
      (read-line fh)
      (while (setq line (read-line fh))
        (setq line (sss:csv-split line))
        (if (and (= (length line) 5) (not (wcmatch (cadr line) "line type*")))
          (setq rows (cons (cons (strcase (car line)) (cdr line)) rows))))
      (close fh)))
  rows)

(defun sss:set-prop (obj pattern value / done)
  (foreach p (vlax-invoke obj 'GetDynamicBlockProperties)
    (if (and (wcmatch (strcase (vla-get-PropertyName p)) pattern) (not (vla-get-ReadOnly p)))
      (if (not (vl-catch-all-error-p
                 (vl-catch-all-apply 'vla-put-Value
                   (list p (vlax-make-variant value (vlax-variant-type (vla-get-Value p)))))))
        (setq done t))))
  done)

(defun sss:get-prop (obj pattern / out)
  (if (= (vla-get-IsDynamicBlock obj) :vlax-true)
    (foreach p (vlax-invoke obj 'GetDynamicBlockProperties)
      (if (and (null out) (wcmatch (strcase (vla-get-PropertyName p)) pattern))
        (setq out (vl-princ-to-string (vlax-variant-value (vla-get-Value p)))))))
  (if out out ""))

(defun c:DYNSWAP (/ map lib doc ss i e o row dyn st new n skipped log k)
  (vl-load-com)
  (setq map (sss:read-map (cond ((findfile "DYNAMIC-FAMILY-MAP.csv"))
                                ((findfile (strcat (getvar "DWGPREFIX") "DYNAMIC-FAMILY-MAP.csv")))
                                (t (getfiled "Family map" "DYNAMIC-FAMILY-MAP" "csv" 0)))))
  (if (null map) (progn (princ "\nDYNSWAP: no family map.") (exit)))
  (setq lib (cond (*sss-library*) ((findfile "DYNAMIC-LIBRARY.dwg")) (t (getfiled "Dynamic block library" "DYNAMIC-LIBRARY" "dwg" 0))))
  (setq *sss-library* lib)
  (setq doc (vla-get-ActiveDocument (vlax-get-acad-object)) n 0 skipped '())
  (setq log (open (strcat (getvar "DWGPREFIX") "DYNSWAP.log") "a"))
  (write-line (strcat "---- DYNSWAP " (getvar "DWGNAME") "  library " lib) log)
  (vla-StartUndoMark doc)
  (if (setq ss (ssget "_X" '((0 . "INSERT"))))
    (progn
      (setq i 0)
      (repeat (sslength ss)
        (setq e (ssname ss i) i (1+ i) o (vlax-ename->vla-object e))
        (if (and (setq row (assoc (strcase (vla-get-EffectiveName o)) map))
                 (/= (strcase (vla-get-EffectiveName o)) (strcase (car (cdr row)))))
          (progn
            (setq dyn (nth 1 row) st (nth 2 row) k (atof (nth 4 row)))
            (if (= st "") (setq st (sss:get-prop o "VISIBILITY*")))   ; a master keeps its own state
            (if (sss:copy-block lib dyn)
              (progn
                (setq new (vla-InsertBlock (vla-ObjectIDToObject doc (vla-get-OwnerID o))
                                           (vla-get-InsertionPoint o) dyn 1.0 1.0 1.0 (vla-get-Rotation o)))
                (if (<= k 0) (setq k 1.0))
                (vla-put-XScaleFactor new (/ (vla-get-XScaleFactor o) k))
                (vla-put-YScaleFactor new (/ (vla-get-YScaleFactor o) k))
                (vla-put-ZScaleFactor new (/ (vla-get-ZScaleFactor o) k))
                (vla-put-Layer new (vla-get-Layer o))
                (if (/= st "") (if (not (sss:set-prop new "VISIBILITY*" st))
                                 (write-line (strcat "  state not found: " dyn " / " st) log)))
                (if (= (nth 3 row) "1") (sss:set-prop new "FLIP*" 1))
                (vla-Delete o)
                (setq n (1+ n)))
              (if (not (member dyn skipped)) (setq skipped (cons dyn skipped)))))))))
  (vla-EndUndoMark doc)
  (foreach d skipped (write-line (strcat "  not in the library: " d) log))
  (write-line (strcat "  " (itoa n) " blocks replaced") log)
  (close log)
  (princ (strcat "\nDYNSWAP: " (itoa n) " static blocks replaced by dynamic blocks"
                 (if skipped (strcat "; " (itoa (length skipped)) " families missing from the library (see DYNSWAP.log)") "")
                 ". UNDO reverses it."))
  (princ))

(defun sss:state-set (tag)
  (sss:ss+ (sss:ss+ (sss:sel (list (cons 8 tag))) (sss:sel (list (cons 8 (strcat tag "$L")))))
           (sss:sel (list (cons 8 (strcat tag "$U"))))))

(defun sss:bclose-discard ()
  ;; leave the Block Editor without saving a half-built family
  (if (= (getvar "BLOCKEDITOR") 1)
    (progn (vl-catch-all-apply 'vl-cmdf '("_.BCLOSE"))
           (while (> (getvar "CMDACTIVE") 0) (command "_Discard")))))

(defun sss:join (lst sep / out)
  (setq out "")
  (foreach s lst (setq out (if (= out "") s (strcat out sep s))))
  out)

;; ---------------------------------------------------------------- run
(defun sss:run (pick / fams vars old done failed r)
  (setq *sss-log* (open (strcat (getvar "DWGPREFIX") "DYNBUILD.log") "a"))
  (sss:log (strcat "---- DYNBUILD v6  " (menucmd "M=$(edtime,$(getvar,date),YYYY-MO-DD HH:MM)")
                   "  AutoCAD " (getvar "ACADVER")))
  (sss:bclose-discard)
  (setq vars '("CMDECHO" "FILEDIA" "CMDDIA" "EXPERT" "ATTREQ" "OSMODE" "INSUNITS" "CLAYER" "PICKFIRST"
               "BACTIONBARMODE" "INSUNITSDEFSOURCE" "INSUNITSDEFTARGET"))
  (setq old (mapcar 'getvar vars))
  (mapcar 'setvar '("CMDECHO" "FILEDIA" "CMDDIA" "EXPERT" "ATTREQ" "OSMODE" "PICKFIRST"
                    "BACTIONBARMODE" "INSUNITSDEFSOURCE" "INSUNITSDEFTARGET")
          '(0 0 0 5 0 0 0 1 0 0))
  (setvar "CLAYER" "0")
  (setq fams (sss:families) done 0 failed '())
  (foreach f fams
    (if (or (null pick) (member (sss:get f 1) pick))
      (progn
        (setq r (vl-catch-all-apply 'sss:build (list f)))
        (if (vl-catch-all-error-p r)
          (progn
            (sss:log (strcat "  FAIL " (sss:get f 1) ": " (vl-catch-all-error-message r)))
            (setq failed (cons (sss:get f 1) failed))
            (sss:finish)
            (sss:bclose-discard))
          (setq done (1+ done))))))
  (mapcar 'setvar vars old)
  (command "_.ZOOM" "_E")
  (sss:log (strcat (itoa done) " families built, " (itoa (length failed)) " stopped"
                   (if failed (strcat ": " (sss:join (reverse failed) ", ")) "")
                   ". Check the PASS / FAIL lines above, then SAVE and send the drawing."))
  (close *sss-log*)
  (setq *sss-log* nil)
  (princ))

(defun c:DYNTEST () (sss:run '("CROSSWALK CONTINENTAL" "LANE WORD" "LOOP DETECTOR SINGLE" "SIGNAL STANDARD")))
(defun c:DYNBUILD () (sss:run nil))
(defun c:DYNONE (/ n) (if (/= "" (setq n (getstring T "\nBlock name (for example LANE WORD or CROSSWALK LADDER): "))) (sss:run (list (strcase n)))))

(princ "\nDYNBUILD v6 loaded. DYNTEST builds four samples; DYNBUILD builds them all; DYNSWAP swaps a plan drawing.")
(princ)
