Templates
------------
A template is a directory with ``template.toml`` (databus and metadata) and one
``<protocol>.toml`` file for each protocol. Conpot validates each file against a
schema at startup.

Templates and trust
~~~~~~~~~~~~~~~~~~~

Treat the template directory as trusted configuration. Load only templates that
you wrote or reviewed, and keep the directory writable only by the operator.

Conpot does not run arbitrary Python from a template:

* Databus ``{ value = "..." }`` expressions and HTTP
  ``<condata source="eval" .../>`` keys use a restricted subset of Python:
  literals, arithmetic, comparisons, conditional expressions, list
  comprehensions and calls to ``abs``, ``bool``, ``bytearray``, ``float``,
  ``int``, ``len``, ``list``, ``max``, ``min``, ``range``, ``round``, ``str``,
  ``tuple``, ``random.randint``, ``random.uniform``, ``random.random``,
  ``random.choice``, ``time.time``, ``time.strftime``, ``time.localtime`` and
  ``time.gmtime``. Other names, attribute access, ``**`` and bit shifts are
  rejected. ``range`` and ``bytearray`` are limited to 1,048,576 items.
* Databus ``{ function = "module.Class" }`` must name a class defined under
  ``conpot.emulators``.
* A proxy ``decoder`` must name a ``ProxyDecoder`` subclass defined under
  ``conpot.protocols``.

A template that breaks these rules fails at startup with an error that names
the expression or class. To use a custom emulator or decoder, add it to the
Conpot source tree.
