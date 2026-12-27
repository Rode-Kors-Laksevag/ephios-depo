document.addEventListener("DOMContentLoaded", () => {
    const exit = document.getElementById("control_exit").value;
    $("header a[href^='/'], nav a[href^='/']").attr("href", (index, href) => exit + encodeURIComponent(href));
});
