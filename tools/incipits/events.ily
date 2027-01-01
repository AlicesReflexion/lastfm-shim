\version "2.24.0"
% Writes what is played to events.txt, a line for each thing, for lilypond.py.

#(define events (open-output-file "events.txt"))
#(define (out . fields) (display (string-join (map (lambda (f) (format #f "~a" f)) fields) "\t") events) (newline events))

#(define (place context)
   (let* ((id (lambda (name) (let ((c (ly:context-find context name))) (if c (object-address c) 0))))
          (now (ly:context-current-moment context)))
     (list (id 'Score) (id 'Staff) (object-address context)
           (ly:context-property context 'currentBarNumber 1)
           (ly:moment-main (ly:context-property context 'measurePosition ZERO-MOMENT))
           (ly:moment-main now) (if (zero? (ly:moment-grace now)) 0 1))))

#(define (length-of event)
   (let ((d (ly:event-property event 'duration)))
     (list (ly:duration-log d) (ly:duration-dot-count d) (ly:duration-scale d))))

#(define (play-engraver context)
   (make-engraver
    (listeners
     ((note-event engraver event)
      (let ((p (ly:event-property event 'pitch)))
        (if (ly:pitch? p)
            (apply out (append '(note) (place context) (length-of event)
                               (list (ly:pitch-notename p) (ly:pitch-alteration p) (ly:pitch-octave p)))))))
     ((rest-event engraver event) (apply out (append '(rest) (place context) (length-of event))))
     ((tie-event engraver event) (apply out (append '(tie) (place context)))))))

#(define (staff-engraver context)
   (let ((before #f))
     (make-engraver
      ((initialize engraver)
       (let ((group (ly:context-parent context)))
         (apply out (append '(staff) (place context) (list (ly:context-name group) (object-address group))))))
      ((process-music engraver)
       (let* ((get (lambda (name default) (ly:context-property context name default)))
              (now (list (get 'clefGlyph "clefs.G") (get 'clefPosition -2) (get 'clefTransposition 0)
                         (* 2 (apply + (map (lambda (k) (if (number? (cdr k)) (cdr k) 0)) (get 'keyAlterations '()))))
                         (car (get 'timeSignatureFraction '(4 . 4))) (cdr (get 'timeSignatureFraction '(4 . 4))))))
         (if (not (equal? now before))
             (begin (apply out (append '(signs) (place context) now)) (set! before now))))))))

\layout {
  \context { \Voice \consists #play-engraver }
  \context { \CueVoice \remove #play-engraver }
  \context { \Staff \consists #staff-engraver }
}
