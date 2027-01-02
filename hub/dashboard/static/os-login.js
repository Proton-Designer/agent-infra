/* The PIN page keeps the "#part" of the address it was reached by (the widget's "Add a note" is /dashboard#scratch): a form sends
   it on only as part of its own address, and the redirect after the PIN then keeps it. */
(function () {
  var form = document.querySelector("form.login-form");
  if (form && window.location.hash) form.setAttribute("action", form.getAttribute("action") + window.location.hash);
})();
